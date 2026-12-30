"""Meta Conversions API: the server sends the paid-plan Purchase (services/meta_capi.py), POST /attribution/meta-identity and the cleanup.

No network and no database: the real sender runs against an httpx.MockTransport that plays the Graph API, and a small stateful fake
connection plays meta_event_log / meta_identity / gen_orders. The real PostgreSQL semantics (ON CONFLICT, the claim, the FKs) are in
tests/test_meta_capi_pg.py (skipped unless a test database is configured).
Run: python -m pytest tests/test_meta_capi.py -q
"""
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from core_functions import data_lifecycle as dl  # noqa: E402
from core_functions import gen_payment_functions as pay_fn  # noqa: E402
from core_functions.auth_dependency import require_identity  # noqa: E402
from core_functions.auth_policy import Identity  # noqa: E402
from router import meta_identity as MI  # noqa: E402
from services import meta_capi as M  # noqa: E402
from test_orders_billing import env, hook, verify  # noqa: E402,F401  (the billing fake database and its HTTP helpers)

D = Decimal
PIXEL, TOKEN = "123456789012345", "EAAB-secret-token"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def utc_naive(hours_ago=1):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def meta_env(monkeypatch):
    for name in ("META_CAPI_TEST_EVENT_CODE", "META_CAPI_SEND_PII", "META_GRAPH_VERSION", "APP_ID", "META_CAPI_SCHEDULER",
                 "META_CAPI_RETRY_INTERVAL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("META_PIXEL_ID", PIXEL)
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)


# ── a fake Graph API ────────────────────────────────────────────────────────────────────────────────────────────────────
class Graph:
    """httpx.MockTransport handler: answers with the queued responses (the last one repeats) and records the requests."""

    def __init__(self, *responses):
        self.responses = list(responses) or [(200, {"events_received": 1, "messages": [], "fbtrace_id": "TRACE1"})]
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return httpx.Response(status, json=body)

    @property
    def transport(self):
        return httpx.MockTransport(self)

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


OK = (200, {"events_received": 1, "messages": [], "fbtrace_id": "TRACE1"})
SERVER_ERROR = (500, {"error": {"message": "An unknown error occurred", "type": "OAuthException", "code": 2, "fbtrace_id": "T500"}})
BAD_PARAM = (400, {"error": {"message": "Invalid parameter", "type": "OAuthException", "code": 100, "error_subcode": 2804003,
                             "fbtrace_id": "T400"}})
BAD_TOKEN = (400, {"error": {"message": "Error validating access token", "type": "OAuthException", "code": 190, "fbtrace_id": "T190"}})


# ── a stateful fake connection ──────────────────────────────────────────────────────────────────────────────────────────
class MetaDb:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.orders = {}          # razorpay_order_id -> row
        self.identities = {}      # user_id -> row
        self.contacts = {}        # user_id -> {email, mobile_number}
        self.log = []             # meta_event_log rows
        self.statements = []
        self.commits = 0

    def add_order(self, oid=1, rid="order_1", user="u1", org="org1", base="6480.00", invoice_base="6480.00", total="7646.00",
                  paid_at=None, mode="new", plan="Prime", activated=True, status="PAID"):
        row = {"order_id": oid, "user_id": user, "org_id": org, "razorpay_order_id": rid, "purchase_mode": mode, "currency": "INR",
               "amount": D(total), "order_base_amount": D(base) if base is not None else None,
               "activated_at": utc_naive(2) if activated else None, "plan_name": plan,
               "invoice_base_amount": D(invoice_base) if invoice_base is not None else None,
               "payment_date": paid_at if paid_at is not None else utc_naive(1), "status": status}
        self.orders[rid] = row
        return row

    def add_identity(self, user="u1", **kw):
        row = {"user_id": user, "anon_id": "anon-123", "platform": "android", "app_version": "1.4.2", "os_version": "14",
               "device_model": "Pixel 8", "locale": "en_IN", "timezone": "Asia/Kolkata", "tracking_enabled": True}
        row.update(kw)
        self.identities[user] = row

    def row(self, key):
        return next((r for r in self.log if r["event_key"] == key), None)

    def due(self, r):
        n = r["next_attempt_at"]
        return (r["status"] == "pending" and (n is None or n <= self.now)) or (r["status"] == "failed" and n is not None and n <= self.now)


class Cur:
    def __init__(self, db):
        self.db, self.rows, self.rowcount = db, [], 0

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        db = self.db
        db.statements.append((text, params))
        self.rows, self.rowcount = [], 0
        if text.startswith("SELECT o.id AS order_id"):
            key = params[0]
            found = [o for o in db.orders.values() if (o["razorpay_order_id"] == key if "o.razorpay_order_id = %s" in text else o["order_id"] == key)]
            self.rows = [dict(found[0])] if found else []
        elif text.startswith("SELECT 1 AS ok FROM meta_identity"):
            self.rows = [{"ok": 1}] if params[0] in db.identities else []
        elif text.startswith("SELECT * FROM meta_identity"):
            self.rows = [dict(db.identities[params[0]])] if params[0] in db.identities else []
        elif text.startswith("SELECT email, mobile_number FROM users"):
            self.rows = [db.contacts[params[0]]] if params[0] in db.contacts else []
        elif text.startswith("INSERT INTO meta_event_log"):
            key, name, order_id, user_id, org_id, value, currency, status, error = params
            if db.row(key) is None:
                db.log.append({"id": len(db.log) + 1, "event_key": key, "event_name": name, "order_id": order_id, "user_id": user_id,
                               "org_id": org_id, "value": value, "currency": currency, "status": status, "attempts": 0,
                               "next_attempt_at": None, "last_error": error, "fbtrace_id": None, "created_at": db.now, "sent_at": None})
                self.rowcount = 1
        elif text.startswith("UPDATE meta_event_log SET next_attempt_at = now() + (%s * interval '1 second') WHERE id = (SELECT"):
            lease, key = params
            r = db.row(key)
            if r and db.due(r):
                r["next_attempt_at"] = db.now + timedelta(seconds=lease)
                self.rows = [dict(r)]
        elif text.startswith("UPDATE meta_event_log SET next_attempt_at = now() + (%s * interval '1 second') WHERE id = %s"):
            seconds, rid = params
            next(r for r in db.log if r["id"] == rid)["next_attempt_at"] = db.now + timedelta(seconds=seconds)
        elif text.startswith("UPDATE meta_event_log SET status = 'sent'"):
            attempts, trace, http_st, meta_resp, rid = params
            r = next(r for r in db.log if r["id"] == rid)
            r.update(status="sent", attempts=attempts, fbtrace_id=trace, last_error=None, next_attempt_at=None, sent_at=db.now)
        elif text.startswith("UPDATE meta_event_log SET status = 'skipped', last_error = %s"):
            error, rid = params
            next(r for r in db.log if r["id"] == rid).update(status="skipped", last_error=error, next_attempt_at=None)
        elif text.startswith("UPDATE meta_event_log SET status = 'failed'"):
            attempts, error, trace, http_st, meta_resp, retry_in, _again, rid = params
            r = next(r for r in db.log if r["id"] == rid)
            r.update(status="failed", attempts=attempts, last_error=error, fbtrace_id=trace or r["fbtrace_id"],
                     next_attempt_at=None if retry_in is None else db.now + timedelta(seconds=retry_in))
        elif text.startswith("SELECT event_key, event_name FROM meta_event_log WHERE"):
            self.rows = [{"event_key": r["event_key"], "event_name": r.get("event_name", "Purchase")}
                         for r in db.log if db.due(r)][: params[0]]
        elif text.startswith("SELECT o.razorpay_order_id FROM gen_orders o"):
            logged = {r["order_id"] for r in db.log}
            self.rows = [{"razorpay_order_id": o["razorpay_order_id"]} for o in db.orders.values()
                         if o["status"] == "PAID" and o["activated_at"] is not None and o["order_id"] not in logged]
        else:
            raise AssertionError("unexpected SQL: " + text)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class Conn:
    def __init__(self, db):
        self.db = db

    def cursor(self, cursor_factory=None):
        return Cur(self.db)

    def commit(self):
        self.db.commits += 1

    def rollback(self):
        pass


@pytest.fixture
def db(monkeypatch):
    d = MetaDb()
    monkeypatch.setattr(M, "get_db_connection", lambda: Conn(d))
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    return d


# ═══════════════════════════════ normalisation and hashing ═══════════════════════════════
def test_email_is_trimmed_lowercased_then_hashed():
    assert M.normalise_email("  John_Smith@Gmail.COM ") == "john_smith@gmail.com"
    assert M.hash_email("  John_Smith@Gmail.COM ") == sha("john_smith@gmail.com")
    assert M.hash_email("not-an-email") is None and M.hash_email("") is None and M.hash_email(None) is None
    assert M.hash_email("del-abc@x.invalid") is None             # the anonymised placeholder of a deleted user


def test_phone_is_digits_with_the_country_code_and_no_leading_zeros():
    assert M.normalise_phone("919876543210") == "919876543210"           # as stored in users.mobile_number
    assert M.normalise_phone("+91 98765-43210") == "919876543210"
    assert M.normalise_phone("9876543210") == "919876543210"             # a bare Indian mobile gets 91
    assert M.normalise_phone("09876543210") == "919876543210"
    assert M.normalise_phone("12345") is None                            # too short to be a number with a country code
    assert M.hash_phone("+91 98765 43210") == sha("919876543210")
    assert M.normalise_phone("deleted-abc123") is None and M.normalise_phone("") is None and M.normalise_phone(None) is None


def test_external_id_is_hashed_lowercase():
    assert M.hash_external_id(" User-1 ") == sha("user-1") and M.hash_external_id("") is None


# ═══════════════════════════════ settings ═══════════════════════════════
def test_settings_defaults_and_enabled(monkeypatch):
    s = M.get_settings()
    assert s.enabled and s.pixel_id == PIXEL and s.access_token == TOKEN and s.send_pii is False
    assert s.graph_version == "v27.0" and s.test_event_code == ""
    monkeypatch.delenv("META_ACCESS_TOKEN")
    assert not M.get_settings().enabled
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("META_PIXEL_ID")
    assert not M.get_settings().enabled


def test_a_bad_graph_version_falls_back(monkeypatch):
    monkeypatch.setenv("META_GRAPH_VERSION", "../evil")
    assert M.get_settings().graph_version == "v27.0"
    monkeypatch.setenv("META_GRAPH_VERSION", "v26.0")
    assert M.get_settings().graph_version == "v26.0"


# ═══════════════════════════════ the payload ═══════════════════════════════
IDENTITY = {"anon_id": "anon-123", "platform": "android", "app_version": "1.4.2", "os_version": "14", "device_model": "Pixel 8",
            "locale": "en_IN", "timezone": "Asia/Kolkata", "tracking_enabled": True}
CTX = {"event_key": "purchase:7", "value": D("6480.00"), "currency": "INR", "user_id": "u1", "event_time": 1766000000,
       "plan_name": "Prime", "purchase_mode": "new", "razorpay_order_id": "order_1"}
CONTACT = {"email": " Owner@Example.com ", "mobile_number": "919876543210"}


def test_the_event_has_the_exact_shape_meta_documents():
    event = M.build_event(CTX, IDENTITY, M.get_settings(), CONTACT)
    assert event == {
        "event_name": "Purchase", "event_time": 1766000000, "event_id": "purchase:7", "action_source": "app",
        "user_data": {"anon_id": "anon-123", "external_id": [sha("u1")]},
        "custom_data": {"value": 6480.0, "currency": "INR", "plan": "Prime", "purchase_mode": "new", "order_id": "order_1"},
        "app_data": {"advertiser_tracking_enabled": 1, "application_tracking_enabled": 1,
                     "extinfo": ["a2", "com.clockyn.app", "1.4.2", "1.4.2", "14", "Pixel 8", "en_IN", "", "", "", "", "", "", "", "",
                                 "Asia/Kolkata"]},
    }


def test_extinfo_has_16_positions_and_i2_for_ios():
    info = M.build_extinfo({**IDENTITY, "platform": "ios", "os_version": None, "device_model": None}, "com.x")
    assert len(info) == 16 and info[0] == "i2" and info[1] == "com.x" and info[4] == "" and info[5] == "" and all(isinstance(i, str) for i in info)
    assert M.build_extinfo({}, "")[0] == "a2"


def test_tracking_disabled_is_sent_as_0():
    event = M.build_event(CTX, {**IDENTITY, "tracking_enabled": False}, M.get_settings())
    assert event["app_data"]["advertiser_tracking_enabled"] == 0


def test_email_and_phone_are_never_sent_unless_the_switch_is_on(monkeypatch):
    event = M.build_event(CTX, IDENTITY, M.get_settings(), CONTACT)
    assert "em" not in event["user_data"] and "ph" not in event["user_data"]
    assert "owner@example.com" not in json.dumps(event) and "9876543210" not in json.dumps(event)
    monkeypatch.setenv("META_CAPI_SEND_PII", "1")
    event = M.build_event(CTX, IDENTITY, M.get_settings(), CONTACT)
    assert event["user_data"]["em"] == [sha("owner@example.com")] and event["user_data"]["ph"] == [sha("919876543210")]
    assert "9876543210" not in json.dumps(event).replace(sha("919876543210"), "")      # only the hash, never the raw number


def test_the_request_body_and_url(monkeypatch):
    s = M.get_settings()
    event = M.build_event(CTX, IDENTITY, s)
    assert M.build_request_body(event, s) == {"data": [event], "access_token": TOKEN}
    assert M.events_url(s) == "https://graph.facebook.com/v27.0/%s/events" % PIXEL
    monkeypatch.setenv("META_CAPI_TEST_EVENT_CODE", "TEST12345")
    assert M.build_request_body(event, M.get_settings())["test_event_code"] == "TEST12345"


def test_the_sender_posts_exact_json_to_the_events_endpoint(monkeypatch):
    monkeypatch.setenv("META_CAPI_TEST_EVENT_CODE", "TEST12345")
    s = M.get_settings()
    event = M.build_event(CTX, IDENTITY, s)
    graph = Graph(OK)
    result = M.send_to_meta(M.build_request_body(event, s), s, transport=graph.transport)
    assert result.ok and result.fbtrace_id == "TRACE1"
    request = graph.requests[0]
    assert request.method == "POST" and str(request.url) == "https://graph.facebook.com/v27.0/%s/events" % PIXEL
    assert request.url.query == b"" and TOKEN not in str(request.url)           # the token never travels in the URL
    assert json.loads(request.content) == {"data": [event], "access_token": TOKEN, "test_event_code": "TEST12345"}


# ═══════════════════════════════ error handling of the sender ═══════════════════════════════
@pytest.mark.parametrize("response, retryable", [(SERVER_ERROR, True), (BAD_TOKEN, True), (BAD_PARAM, False),
                                                 ((429, {}), True), ((503, {}), True), ((404, {"x": 1}), False)])
def test_errors_are_classified(response, retryable):
    s = M.get_settings()
    result = M.send_to_meta({"data": []}, s, transport=Graph(response).transport)
    assert not result.ok and result.retryable is retryable and result.error


def test_the_error_keeps_the_fbtrace_id_and_never_the_token():
    s = M.get_settings()
    result = M.send_to_meta({"data": []}, s, transport=Graph((400, {"error": {"message": "bad %s" % TOKEN, "code": 100, "fbtrace_id": "AbC"}})).transport)
    assert result.fbtrace_id == "AbC" and TOKEN not in result.error and "code 100" in result.error


def test_zero_events_received_is_a_failure_even_with_http_200():
    result = M.send_to_meta({"data": []}, M.get_settings(), transport=Graph((200, {"events_received": 0, "messages": ["bad"]})).transport)
    assert not result.ok and not result.retryable


def test_a_network_error_is_retryable_and_never_raises():
    def boom(request):
        raise httpx.ConnectError("no route to " + TOKEN)
    result = M.send_to_meta({"data": []}, M.get_settings(), transport=httpx.MockTransport(boom))
    assert not result.ok and result.retryable and TOKEN not in result.error


def test_the_backoff_doubles_and_is_capped():
    assert [M.backoff_seconds(n) for n in (1, 2, 3, 4)] == [60, 120, 240, 480]
    assert M.backoff_seconds(30) == M.BACKOFF_MAX_SECONDS


# ═══════════════════════════════ the log row and the send ═══════════════════════════════
def test_recording_an_order_writes_one_pending_row_with_the_ex_gst_value(db):
    db.add_order(base="6000.00", invoice_base="6480.00", total="7646.00")
    db.add_identity()
    assert M.record_purchase("order_1") == "purchase:1"
    row = db.row("purchase:1")
    assert row["status"] == "pending" and row["value"] == D("6480.00") and row["currency"] == "INR"      # the invoice base, not the total
    assert row["event_name"] == "Purchase" and row["order_id"] == 1 and row["user_id"] == "u1" and row["org_id"] == "org1"


def test_the_value_falls_back_to_the_order_base_then_to_the_total_without_gst(db):
    db.add_order(invoice_base=None, base="6000.00")
    db.add_identity()
    M.record_purchase("order_1")
    assert db.row("purchase:1")["value"] == D("6000.00")
    db.add_order(oid=2, rid="order_2", invoice_base=None, base=None, total="1180.00")
    M.record_purchase("order_2")
    assert db.row("purchase:2")["value"] == D("1000.00")


def test_unconfigured_orders_are_logged_as_skipped_never_an_error(db, monkeypatch):
    monkeypatch.delenv("META_ACCESS_TOKEN")
    db.add_order()
    db.add_identity()
    assert M.record_purchase("order_1") == "purchase:1"
    row = db.row("purchase:1")
    assert row["status"] == "skipped" and row["last_error"] == "meta_not_configured"
    graph = Graph(OK)
    assert M.process_event("purchase:1", transport=graph.transport) is None and graph.requests == []


def test_an_order_without_an_identity_row_is_skipped_with_the_reason(db):
    db.add_order()
    M.record_purchase("order_1")
    row = db.row("purchase:1")
    assert row["status"] == "skipped" and row["last_error"] == "no_meta_identity"


def test_a_zero_value_order_is_skipped(db):
    db.add_order(invoice_base="0.00", base="0.00", total="0.00")
    db.add_identity()
    M.record_purchase("order_1")
    assert db.row("purchase:1")["last_error"] == "zero_value"


def test_an_unknown_order_records_nothing(db):
    assert M.record_purchase("order_nope") is None and db.log == []


def test_recording_twice_keeps_one_row_and_sends_once(db):
    db.add_order()
    db.add_identity()
    graph = Graph(OK)
    assert M.record_purchase("order_1") == "purchase:1" and M.record_purchase("order_1") == "purchase:1"
    assert len(db.log) == 1
    assert "ON CONFLICT (event_key) DO NOTHING" in [s for s, _ in db.statements if s.startswith("INSERT INTO meta_event_log")][0]
    assert M.process_event("purchase:1", transport=graph.transport) == "sent"
    assert M.process_event("purchase:1", transport=graph.transport) is None           # sent rows are never due again
    assert len(graph.requests) == 1


def test_a_claimed_row_is_not_sent_twice_while_the_lease_holds(db):
    db.add_order()
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(SERVER_ERROR)
    assert M.process_event("purchase:1", transport=graph.transport) == "failed"
    assert M.process_event("purchase:1", transport=graph.transport) is None           # next_attempt_at is in the future
    assert len(graph.requests) == 1


def test_a_successful_send_marks_the_row_sent_with_the_trace_id(db):
    db.add_order()
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(OK)
    assert M.process_event("purchase:1", transport=graph.transport) == "sent"
    row = db.row("purchase:1")
    assert row["status"] == "sent" and row["attempts"] == 1 and row["fbtrace_id"] == "TRACE1" and row["sent_at"] is not None
    assert row["last_error"] is None and row["next_attempt_at"] is None
    body = graph.bodies()[0]
    event = body["data"][0]
    assert event["event_id"] == "purchase:1" and event["event_name"] == "Purchase" and event["action_source"] == "app"
    assert event["custom_data"]["value"] == 6480.0 and event["custom_data"]["currency"] == "INR"      # ex GST, not 7646
    assert event["user_data"]["anon_id"] == "anon-123" and "em" not in event["user_data"] and "ph" not in event["user_data"]
    assert body["access_token"] == TOKEN and "test_event_code" not in body


def test_event_time_is_the_payment_time(db):
    paid = utc_naive(3).replace(microsecond=0)
    db.add_order(paid_at=paid)
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(OK)
    M.process_event("purchase:1", transport=graph.transport)
    assert graph.bodies()[0]["data"][0]["event_time"] == int(paid.replace(tzinfo=timezone.utc).timestamp())


def test_pii_goes_out_only_with_the_switch(db, monkeypatch):
    db.add_order()
    db.add_identity()
    db.contacts["u1"] = CONTACT
    M.record_purchase("order_1")
    monkeypatch.setenv("META_CAPI_SEND_PII", "true")
    graph = Graph(OK)
    M.process_event("purchase:1", transport=graph.transport)
    user_data = graph.bodies()[0]["data"][0]["user_data"]
    assert user_data["em"] == [sha("owner@example.com")] and user_data["ph"] == [sha("919876543210")]


def test_retry_with_exponential_backoff_then_success(db):
    db.add_order()
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(SERVER_ERROR, SERVER_ERROR, OK)
    start = db.now
    assert M.process_event("purchase:1", transport=graph.transport) == "failed"
    row = db.row("purchase:1")
    assert row["status"] == "failed" and row["attempts"] == 1 and row["fbtrace_id"] == "T500"
    assert row["next_attempt_at"] == start + timedelta(seconds=60) and "code 2" in row["last_error"]
    db.now = start + timedelta(seconds=61)
    assert M.process_event("purchase:1", transport=graph.transport) == "failed"
    assert row["attempts"] == 2 and row["next_attempt_at"] == db.now + timedelta(seconds=120)
    db.now += timedelta(seconds=121)
    assert M.process_event("purchase:1", transport=graph.transport) == "sent"
    assert row["status"] == "sent" and row["attempts"] == 3 and row["last_error"] is None and row["next_attempt_at"] is None
    assert len(graph.requests) == 3


def test_it_gives_up_after_the_maximum_number_of_attempts(db):
    db.add_order()
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(SERVER_ERROR)
    row = db.row("purchase:1")
    for n in range(1, M.MAX_ATTEMPTS + 1):
        db.now += timedelta(days=1)
        assert M.process_event("purchase:1", transport=graph.transport) == "failed"
        assert row["attempts"] == n
    assert row["status"] == "failed" and row["next_attempt_at"] is None           # final: nothing is due any more
    db.now += timedelta(days=30)
    assert M.process_event("purchase:1", transport=graph.transport) is None
    assert len(graph.requests) == M.MAX_ATTEMPTS


def test_a_permanent_error_is_final_at_once(db):
    db.add_order()
    db.add_identity()
    M.record_purchase("order_1")
    assert M.process_event("purchase:1", transport=Graph(BAD_PARAM).transport) == "failed"
    row = db.row("purchase:1")
    assert row["attempts"] == 1 and row["next_attempt_at"] is None and row["fbtrace_id"] == "T400" and "code 100" in row["last_error"]


def test_an_event_older_than_six_and_a_half_days_is_not_sent(db):
    db.add_order(paid_at=utc_naive(24 * 7))
    db.add_identity()
    M.record_purchase("order_1")
    graph = Graph(OK)
    assert M.process_event("purchase:1", transport=graph.transport) == "failed"
    assert graph.requests == [] and db.row("purchase:1")["next_attempt_at"] is None


def test_the_tick_sends_due_rows_and_records_missed_orders(db, monkeypatch):
    db.add_identity()
    db.add_order(oid=1, rid="order_1")                       # activated, no log row: the hook never ran
    db.add_order(oid=2, rid="order_2", activated=False, status="CREATED")
    graph = Graph(OK)
    assert M.tick(transport=graph.transport) == {"recorded": 1, "sent": 1, "failed": 0, "skipped": 0}
    assert db.row("purchase:1")["status"] == "sent" and db.row("purchase:2") is None
    assert M.tick(transport=graph.transport) == {"recorded": 0, "sent": 0, "failed": 0, "skipped": 0}
    assert len(graph.requests) == 1


def test_the_tick_retries_a_failed_row_once_it_is_due(db):
    db.add_identity()
    db.add_order()
    M.record_purchase("order_1")
    graph = Graph(SERVER_ERROR, OK)
    assert M.tick(transport=graph.transport)["failed"] == 1
    assert M.tick(transport=graph.transport)["sent"] == 0                         # not due yet
    db.now += timedelta(seconds=61)
    assert M.tick(transport=graph.transport)["sent"] == 1


def test_nothing_is_sent_when_meta_is_unconfigured_and_the_row_waits(db, monkeypatch):
    db.add_identity()
    db.add_order()
    M.record_purchase("order_1")                                                # pending
    monkeypatch.delenv("META_PIXEL_ID")
    graph = Graph(OK)
    assert M.process_event("purchase:1", transport=graph.transport) is None
    row = db.row("purchase:1")
    assert graph.requests == [] and row["status"] == "pending" and row["attempts"] == 0 and row["next_attempt_at"] > db.now


def test_process_event_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("database down")
    monkeypatch.setattr(M, "get_db_connection", boom)
    assert M.process_event("purchase:1") is None
    M.record_and_send("order_1")                                                # swallows too
    assert M.tick() == {"recorded": 0, "sent": 0, "failed": 0, "skipped": 0}


# ═══════════════════════════════ the payment hook ═══════════════════════════════
@pytest.fixture
def scheduled(monkeypatch):
    calls = []
    monkeypatch.setattr(M, "schedule_purchase", lambda order_id, force=False: calls.append(order_id) or True)
    return calls


def test_verify_then_webhook_reports_the_purchase_once(env, scheduled):
    env.db.add_order()
    assert verify(env).status_code == 200
    assert hook(env, "payment.captured").status_code == 200                      # the second path finds it already activated
    assert scheduled == ["order_1"]


def test_webhook_then_verify_reports_the_purchase_once(env, scheduled):
    env.db.add_order()
    assert hook(env, "payment.captured").status_code == 200
    assert verify(env).status_code == 200
    assert scheduled == ["order_1"]


def test_double_verify_and_retried_webhooks_report_once(env, scheduled):
    env.db.add_order()
    verify(env)
    verify(env)
    hook(env, "payment.captured", event_id="evt_1")
    hook(env, "payment.captured", event_id="evt_2")
    assert scheduled == ["order_1"]


def test_a_payment_that_is_not_activated_reports_nothing(env, scheduled):
    env.db.add_order()
    assert verify(env, signature="bad").status_code == 400
    assert hook(env, "payment.captured", amount=100).status_code == 200            # a different amount: flagged, never activated
    assert scheduled == []


def test_a_failing_tracker_never_breaks_the_payment(env, monkeypatch):
    def boom(order_id, force=False):
        raise RuntimeError("meta exploded")
    monkeypatch.setattr(M, "schedule_purchase", boom)
    env.db.add_order()
    r = verify(env)
    assert r.status_code == 200 and r.json()["success"] is True and env.db.orders[0]["status"] == "PAID"


def test_track_purchase_only_acts_on_an_activated_result(scheduled):
    pay_fn.track_purchase_for_result({"state": pay_fn.ALREADY}, "order_1")
    pay_fn.track_purchase_for_result({"state": pay_fn.BLOCKED}, "order_1")
    pay_fn.track_purchase_for_result({}, "order_1")
    pay_fn.track_purchase_for_result(None, "order_1")
    assert scheduled == []
    pay_fn.track_purchase_for_result({"state": pay_fn.ACTIVATED}, "order_9")
    assert scheduled == ["order_9"]


def test_schedule_purchase_is_off_under_pytest_and_never_blocks(monkeypatch):
    started = []
    monkeypatch.setattr(M.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: started.append(kw)})())
    assert M.schedule_purchase("order_1") is False and started == []             # pytest is loaded: a no-op
    assert M.schedule_purchase("order_1", force=True) is True
    assert started[0]["daemon"] is True and started[0]["args"] == ("order_1",)
    assert M.schedule_purchase("") is False


# ═══════════════════════════════ the scheduler ═══════════════════════════════
def test_the_scheduler_is_off_under_pytest_and_when_switched_off(monkeypatch):
    assert M.start_scheduler() is None
    monkeypatch.setenv("META_CAPI_SCHEDULER", "0")
    assert M.scheduler_enabled() is False
    monkeypatch.delenv("META_CAPI_SCHEDULER")
    assert M.scheduler_enabled() is True
    assert M.scheduler_interval() == 60.0
    monkeypatch.setenv("META_CAPI_RETRY_INTERVAL", "5")
    assert M.scheduler_interval() == 5.0
    monkeypatch.setenv("META_CAPI_RETRY_INTERVAL", "0")
    assert M.scheduler_interval() == 60.0


def test_the_scheduler_starts_once_and_stops(monkeypatch):
    import asyncio
    ticks = []
    monkeypatch.setattr(M, "tick", lambda: ticks.append(1))

    async def run():
        first = M.start_scheduler(force=True)
        second = M.start_scheduler(force=True)
        assert first is second                                                   # no double start
        await asyncio.sleep(0.05)
        await M.stop_scheduler()
        assert M._scheduler_task is None
    asyncio.run(run())
    assert ticks


def test_app_registers_the_scheduler_and_the_router():
    text = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "meta_capi.start_scheduler()" in text and "meta_capi.stop_scheduler()" in text and "app.include_router(meta_identity.router)" in text


# ═══════════════════════════════ POST /attribution/meta-identity ═══════════════════════════════
class IdCursor:
    def __init__(self, store):
        self.store = store

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.store.log.append((text, params))
        if self.store.fail:
            raise RuntimeError("password authentication failed for user x")

    def close(self):
        pass


class IdConn:
    def __init__(self, store):
        self.store = store

    def cursor(self, **kw):
        return IdCursor(self.store)

    def commit(self):
        self.store.events.append("commit")

    def rollback(self):
        self.store.events.append("rollback")


class IdStore:
    def __init__(self, fail=False):
        self.fail, self.log, self.events = fail, [], []


@pytest.fixture
def identity_client(monkeypatch):
    def build(fail=False, user="u1", authenticated=True):
        store = IdStore(fail)
        monkeypatch.setattr(MI, "get_db_connection", lambda: IdConn(store))
        monkeypatch.setattr(MI, "return_connection", lambda c: None)
        app = FastAPI()
        app.include_router(MI.router)
        if authenticated:
            app.dependency_overrides[require_identity] = lambda: Identity(user_id=user, org_id="org1", role_id=1)
        return TestClient(app), store
    return build


GOOD = {"anon_id": "anon-123", "platform": "android", "app_version": "1.4.2", "os_version": "14", "device_model": "Pixel 8",
        "locale": "en_IN", "timezone": "Asia/Kolkata", "tracking_enabled": True}


def test_the_identity_is_upserted_for_the_token_user(identity_client):
    client, store = identity_client(user="owner-9")
    r = client.post("/attribution/meta-identity", json=GOOD)
    assert r.status_code == 200 and r.json() == {"success": True}
    sql, params = store.log[0]
    assert sql.startswith("INSERT INTO meta_identity") and "ON CONFLICT (user_id) DO UPDATE" in sql and "updated_at = now()" in sql
    # first 9 params are the original fields; the rest are the new migration-051 fields (all None when not sent)
    assert params[:9] == ("owner-9", "anon-123", "android", "1.4.2", "14", "Pixel 8", "en_IN", "Asia/Kolkata", True)
    assert all(p is None for p in params[9:])   # new fields default to None when not in the request body
    assert store.events == ["commit"]


def test_a_user_id_in_the_body_is_ignored(identity_client):
    client, store = identity_client(user="owner-9")
    client.post("/attribution/meta-identity", json={**GOOD, "user_id": "someone-else"})
    assert store.log[0][1][0] == "owner-9"


def test_optional_fields_default_and_long_values_are_cut(identity_client):
    client, store = identity_client()
    r = client.post("/attribution/meta-identity", json={"anon_id": "a", "platform": "ios", "device_model": "x" * 150, "locale": " "})
    assert r.json() == {"success": True}
    params = store.log[0][1]
    assert params[2] == "ios" and params[3] is None and params[5] == "x" * 100 and params[6] is None and params[8] is False


@pytest.mark.parametrize("body", [{**GOOD, "platform": "windows"}, {**GOOD, "anon_id": ""}, {**GOOD, "anon_id": "x" * 65},
                                  {**GOOD, "anon_id": "   "}, {"platform": "ios"}, {**GOOD, "app_version": "v" * 201}])
def test_a_bad_body_is_refused_and_writes_nothing(identity_client, body):
    client, store = identity_client()
    assert client.post("/attribution/meta-identity", json=body).status_code == 422 and store.log == []


def test_a_database_failure_is_swallowed(identity_client):
    client, store = identity_client(fail=True)
    r = client.post("/attribution/meta-identity", json=GOOD)
    assert r.status_code == 200 and r.json() == {"success": True} and store.events == ["rollback"]
    assert "password" not in r.text


def test_without_a_login_the_endpoint_answers_401(identity_client):
    client, store = identity_client(authenticated=False)
    assert client.post("/attribution/meta-identity", json=GOOD).status_code == 401 and store.log == []


def test_the_route_is_authenticated_by_default_policy():
    from core_functions import auth_policy
    assert auth_policy.classify("POST", "/attribution/meta-identity") == auth_policy.AUTHENTICATED


# ═══════════════════════════════ account deletion ═══════════════════════════════
class LogCursor:
    def __init__(self):
        self.log = []

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))


def test_anonymising_a_user_deletes_the_identity_and_detaches_the_event_log():
    cur = LogCursor()
    dl.anonymise_user_row(cur, "u1", datetime(2026, 12, 1))
    sqls = {s: p for s, p in cur.log}
    assert sqls["DELETE FROM meta_identity WHERE user_id = %s"] == ("u1",)
    cancel = [s for s in sqls if s.startswith("UPDATE meta_event_log SET status = 'skipped'")][0]
    assert "status IN ('pending', 'failed')" in cancel and "'account_deleted'" in cancel and sqls[cancel] == ("u1",)
    assert sqls["UPDATE meta_event_log SET user_id = NULL, org_id = NULL WHERE user_id = %s"] == ("u1",)
    order = [s for s, _ in cur.log]
    assert order.index(cancel) < order.index("UPDATE meta_event_log SET user_id = NULL, org_id = NULL WHERE user_id = %s")   # cancel first, then detach


# ═══════════════════════════════ schema, migration and docs ═══════════════════════════════
def _create_block(text, table):
    m = re.search(r"CREATE TABLE IF NOT EXISTS (?:\w+\.)?%s \((.*?)\n\);" % table, text, re.S)
    assert m, table
    cols = [re.sub(r"\s+", " ", line.split("--")[0]).strip().rstrip(",") for line in m.group(1).splitlines()]
    return [c for c in cols if c and not c.startswith("CONSTRAINT")]


def test_the_migration_the_baseline_and_the_fresh_file_define_the_same_tables():
    texts = {n: (ROOT / n).read_text(encoding="utf-8") for n in ("migrations/046_meta_capi.sql", "clockyn_ddl_latest.sql", "clockyn_ddl_fresh.sql")}
    # migration 046 defines the original meta_identity columns; DDL files have the full set including migration 051 additions.
    mi_046 = set(c.split()[0] for c in _create_block(texts["migrations/046_meta_capi.sql"], "meta_identity"))
    mi_latest = set(c.split()[0] for c in _create_block(texts["clockyn_ddl_latest.sql"], "meta_identity"))
    mi_fresh = set(c.split()[0] for c in _create_block(texts["clockyn_ddl_fresh.sql"], "meta_identity"))
    assert mi_046.issubset(mi_latest), f"DDL latest missing migration-046 meta_identity columns: {mi_046 - mi_latest}"
    assert mi_046.issubset(mi_fresh), f"DDL fresh missing migration-046 meta_identity columns: {mi_046 - mi_fresh}"
    # The two DDL files must define meta_identity identically (both should have migration-051 columns).
    assert mi_latest == mi_fresh, f"DDL files differ in meta_identity columns"
    new_051 = {"timezone_abbr", "carrier", "screen_width", "screen_height", "screen_density", "cpu_cores", "storage_total", "storage_free", "madid"}
    assert new_051.issubset(mi_latest), f"DDL latest missing migration-051 meta_identity columns: {new_051 - mi_latest}"
    # meta_event_log gained columns in migration 050: the two DDL files must agree with each other (the latest schema).
    assert _create_block(texts["clockyn_ddl_latest.sql"], "meta_event_log") \
        == _create_block(texts["clockyn_ddl_fresh.sql"], "meta_event_log"), \
        "clockyn_ddl_latest and clockyn_ddl_fresh must define meta_event_log identically"
    # The DDL files must have all base columns from migration 046.
    base_046 = {"id", "event_key", "event_name", "order_id", "user_id", "org_id", "value", "currency", "status",
                "attempts", "next_attempt_at", "last_error", "fbtrace_id", "created_at", "sent_at"}
    ddl_cols = {c.split()[0] for c in _create_block(texts["clockyn_ddl_latest.sql"], "meta_event_log")}
    assert base_046.issubset(ddl_cols), f"DDL missing base columns: {base_046 - ddl_cols}"
    # The DDL files must also have the new columns from migration 050.
    new_050 = {"payload_json", "http_status", "meta_response_json", "test_event", "updated_at"}
    assert new_050.issubset(ddl_cols), f"DDL missing migration 050 columns: {new_050 - ddl_cols}"
    for name, text in texts.items():
        if name in ("clockyn_ddl_latest.sql", "clockyn_ddl_fresh.sql"):
            assert "meta_event_log_event_key_key UNIQUE (event_key)" in text and "meta_event_log_status_check" in text and "pending_identity" in text, name
        assert "CHECK (platform IN ('ios', 'android'))" in text and "ON DELETE CASCADE" in text, name
        assert "idx_meta_event_log_due" in text and "(status, next_attempt_at)" in text and "idx_meta_event_log_created" in text, name
    cols = [c.split()[0] for c in _create_block(texts["migrations/046_meta_capi.sql"], "meta_identity")]
    assert cols == ["user_id", "anon_id", "platform", "app_version", "os_version", "device_model", "locale", "timezone", "tracking_enabled",
                    "created_at", "updated_at"]
    cols = [c.split()[0] for c in _create_block(texts["migrations/046_meta_capi.sql"], "meta_event_log")]
    assert cols == ["id", "event_key", "event_name", "order_id", "user_id", "org_id", "value", "currency", "status", "attempts",
                    "next_attempt_at", "last_error", "fbtrace_id", "created_at", "sent_at"]


def test_the_migration_is_idempotent_and_has_no_transaction_control():
    text = (ROOT / "migrations/046_meta_capi.sql").read_text(encoding="utf-8")
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    assert code.count("CREATE TABLE IF NOT EXISTS") == 2 and code.count("CREATE INDEX IF NOT EXISTS") == 2
    assert not re.search(r"\b(BEGIN|COMMIT|CONCURRENTLY|DROP|TRUNCATE|DELETE FROM|UPDATE)\b", code, re.I)


def test_the_module_header_states_the_verified_spec_and_what_is_not():
    text = (ROOT / "services/meta_capi.py").read_text(encoding="utf-8")
    assert "SPEC FACTS" in text and "NOT VERIFIED" in text and "{DATASET_ID}/events" in text and "extinfo" in text
