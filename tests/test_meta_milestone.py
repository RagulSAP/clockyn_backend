"""DB-free tests for server-side Meta CAPI milestone events (services/meta_capi.py milestone path).

Covers: build_milestone_event, record_milestone_event, process_milestone_event, schedule_milestone,
company_milestones._schedule_capi wiring, and the tick() dispatcher for milestone vs Purchase rows.

No network and no database: a fake connection plays meta_event_log and an httpx.MockTransport plays Meta.
Run: python -m pytest tests/test_meta_milestone.py -q
"""
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services import meta_capi as M  # noqa: E402
from core_functions import company_milestones as cm  # noqa: E402

PIXEL, TOKEN = "123456789012345", "EAAB-secret"


# ── fixtures ────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def meta_env(monkeypatch):
    for name in ("META_CAPI_TEST_EVENT_CODE", "META_CAPI_SEND_PII", "META_GRAPH_VERSION",
                 "META_CAPI_SCHEDULER", "META_CAPI_RETRY_INTERVAL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("META_PIXEL_ID", PIXEL)
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)


OK_RESPONSE = (200, {"events_received": 1, "messages": [], "fbtrace_id": "TRACE1"})
ERR_RESPONSE = (400, {"error": {"message": "bad", "type": "OAuthException", "code": 100,
                                "error_subcode": None, "fbtrace_id": "TRACE_ERR"}})
TEMP_ERR = (500, {"error": {"message": "tmp", "type": "OAuthException", "code": 2,
                             "error_subcode": None, "fbtrace_id": "TRACE_TMP"}})


class Graph:
    """httpx.MockTransport: queued responses, records requests."""
    def __init__(self, *responses):
        self.responses = list(responses) or [OK_RESPONSE]
        self.requests: List[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        code, body = self.responses[0] if len(self.responses) == 1 else self.responses.pop(0)
        return httpx.Response(code, json=body)


def _transport(*responses):
    return httpx.MockTransport(Graph(*responses).handle_request)


# ── fake database ────────────────────────────────────────────────────────────────────────────────────────────────────────
class FakeLog:
    """Minimal fake of the meta_event_log table for milestone events."""
    def __init__(self):
        self.rows: Dict[str, Dict[str, Any]] = {}   # event_key → row
        self._next_id = 1
        self._conn = None

    def insert(self, event_key, event_name, org_id, status, last_error, test_event, payload_json):
        if event_key in self.rows:
            return False   # ON CONFLICT DO NOTHING
        self.rows[event_key] = {
            "id": self._next_id, "event_key": event_key, "event_name": event_name,
            "org_id": org_id, "status": status, "last_error": last_error,
            "test_event": test_event, "payload_json": payload_json,
            "attempts": 0, "next_attempt_at": None, "created_at": datetime.now(timezone.utc),
            "fbtrace_id": None, "http_status": None, "meta_response_json": None, "sent_at": None,
        }
        self._next_id += 1
        return True

    def update(self, row_id, **kw):
        for row in self.rows.values():
            if row["id"] == row_id:
                row.update(kw)
                return

    def get_due(self, key):
        row = self.rows.get(key)
        if row is None:
            return None
        if row["status"] in ("sent", "skipped", "pending_identity"):
            return None
        if row.get("next_attempt_at") and row["next_attempt_at"] > datetime.now(timezone.utc):
            return None
        return row


_DEFAULT_IDENTITY = {
    "user_id": "org-1", "anon_id": "anon-abc", "platform": "android", "app_version": "2.1.0",
    "os_version": "14", "device_model": "Pixel 7", "locale": "en_IN", "timezone": "Asia/Kolkata",
    "tracking_enabled": True, "madid": "aaaabbbb-cccc-dddd-eeee-ffffgggghhh",
    "timezone_abbr": "IST", "carrier": "Jio", "screen_width": "1080", "screen_height": "2400",
    "screen_density": "420", "cpu_cores": "8", "storage_total": "32", "storage_free": "12",
}


_IDENTITY_DEFAULT = object()   # sentinel: use _DEFAULT_IDENTITY


def _make_fake_db(log: FakeLog, identity=_IDENTITY_DEFAULT):
    """Patch get_db_connection / return_connection with a fake that drives FakeLog.
    `identity` = what to return for SELECT * FROM meta_identity queries.
    Pass identity=None to simulate "no row found"; omit for the default test identity."""
    if identity is _IDENTITY_DEFAULT:
        identity = dict(_DEFAULT_IDENTITY)

    class FakeCursor:
        def __init__(self):
            self._rows: List[Dict] = []
            self.rowcount = -1

        def execute(self, sql, params=None):
            s = " ".join(sql.split())
            self._rows = []
            if "INSERT INTO meta_event_log" in s and "ON CONFLICT" in s:
                (ek, en, org, status, err, te, payload) = params
                inserted = log.insert(ek, en, org, status, err, te, payload)
                self.rowcount = 1 if inserted else 0
            elif s.startswith("UPDATE meta_event_log SET next_attempt_at"):
                # _claim: find the due row and return it
                lease_secs = params[0]
                key = params[1]
                row = log.get_due(key)
                if row:
                    due_at = datetime.now(timezone.utc) + timedelta(seconds=lease_secs)
                    log.update(row["id"], next_attempt_at=due_at)
                    self._rows = [dict(row)]
            elif "UPDATE meta_event_log SET status = 'sent'" in s:
                attempts, fbtrace, http_st, meta_resp, rid = params
                log.update(rid, status="sent", attempts=attempts, fbtrace_id=fbtrace,
                           http_status=http_st, meta_response_json=meta_resp,
                           last_error=None, next_attempt_at=None, sent_at=datetime.now(timezone.utc))
            elif "UPDATE meta_event_log SET status = 'failed'" in s:
                attempts, error, fbtrace, http_st, meta_resp, retry_in, _, rid = params
                log.update(rid, status="failed", attempts=attempts, last_error=error,
                           fbtrace_id=fbtrace, http_status=http_st, meta_response_json=meta_resp,
                           next_attempt_at=(datetime.now(timezone.utc) + timedelta(seconds=retry_in)
                                            if retry_in is not None else None))
            elif "UPDATE meta_event_log SET status = 'pending_identity'" in s:
                rid = params[0]
                log.update(rid, status="pending_identity", next_attempt_at=None)
            elif "UPDATE meta_event_log SET status = 'skipped'" in s:
                error, rid = params
                log.update(rid, status="skipped", last_error=error)
            elif "UPDATE meta_event_log SET next_attempt_at = now()" in s:
                secs, rid = params
                log.update(rid, next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=secs))
            elif "SELECT event_key, event_name FROM meta_event_log" in s:
                limit = params[0]
                self._rows = [{"event_key": r["event_key"], "event_name": r["event_name"]}
                              for r in list(log.rows.values())
                              if r["status"] in ("pending", "failed") and
                              (r.get("next_attempt_at") is None or r["next_attempt_at"] <= datetime.now(timezone.utc))
                              ][:limit]
            elif "FROM meta_identity WHERE user_id" in s:
                if identity is not None:
                    self._rows = [dict(identity)]

        def fetchone(self):
            return self._rows.pop(0) if self._rows else None

        def fetchall(self):
            rows, self._rows = self._rows, []
            return rows

    class FakeConn:
        def __init__(self):
            self.cursor_obj = FakeCursor()
            self.committed = 0
            self.rolled_back = 0

        def cursor(self, cursor_factory=None):
            return self.cursor_obj

        def commit(self):
            self.committed += 1

        def rollback(self):
            self.rolled_back += 1

    conn = FakeConn()
    return conn


# ── build_milestone_event ────────────────────────────────────────────────────────────────────────────────────────────────
def test_build_milestone_event_shape():
    s = M.get_settings()
    ev = M.build_milestone_event("org-123", "company_activated", s, 1_700_000_000)
    assert ev["event_name"] == "CompanyActivated"
    assert ev["event_id"] == "company_activated:org-123"
    assert ev["action_source"] == "app"
    assert ev["event_time"] == 1_700_000_000
    assert len(ev["app_data"]["extinfo"]) == 16
    assert ev["app_data"]["advertiser_tracking_enabled"] == 0
    # hashed org_id as external_id, no anon_id, no PII
    assert "external_id" in ev["user_data"]
    assert "anon_id" not in ev["user_data"]
    assert "em" not in ev["user_data"]


def test_build_milestone_event_all_milestones():
    s = M.get_settings()
    for milestone, event_name in M.MILESTONE_EVENT_MAP.items():
        ev = M.build_milestone_event("org-x", milestone, s, 1_700_000_000)
        assert ev["event_name"] == event_name


def test_milestone_event_map_round_trips():
    for milestone, name in M.MILESTONE_EVENT_MAP.items():
        assert M._EVENT_TO_MILESTONE[name] == milestone


# ── record_milestone_event ───────────────────────────────────────────────────────────────────────────────────────────────
def test_record_milestone_event_inserts_pending_row(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)

    key = M.record_milestone_event("org-1", "company_activated")
    assert key == "company_activated:org-1"
    row = log.rows[key]
    assert row["status"] == "pending"
    assert row["event_name"] == "CompanyActivated"
    assert row["test_event"] is False
    assert row["payload_json"] is not None
    assert json.loads(row["payload_json"])["data"][0]["event_name"] == "CompanyActivated"


def test_record_milestone_event_includes_test_code(monkeypatch):
    monkeypatch.setenv("META_CAPI_TEST_EVENT_CODE", "TEST99")
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)

    key = M.record_milestone_event("org-1", "first_punch_in")
    assert log.rows[key]["test_event"] is True


def test_record_milestone_event_skipped_when_not_configured(monkeypatch):
    monkeypatch.delenv("META_PIXEL_ID")
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)

    key = M.record_milestone_event("org-1", "company_created")
    assert key == "company_created:org-1"
    row = log.rows[key]
    assert row["status"] == "skipped"
    assert row["last_error"] == M.SKIP_NOT_CONFIGURED


def test_record_unknown_milestone_returns_none(monkeypatch):
    assert M.record_milestone_event("org-1", "unknown_thing") is None


def test_record_conflict_do_nothing_returns_key(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "company_activated")
    key2 = M.record_milestone_event("org-1", "company_activated")   # second call: ON CONFLICT DO NOTHING
    assert key2 == "company_activated:org-1"
    assert len(log.rows) == 1    # still one row


# ── process_milestone_event ──────────────────────────────────────────────────────────────────────────────────────────────
def test_process_milestone_event_sent(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "company_activated")

    graph = Graph(OK_RESPONSE)
    result = M.process_milestone_event("company_activated:org-1",
                                       transport=httpx.MockTransport(graph.handle_request))
    assert result == "sent"
    row = log.rows["company_activated:org-1"]
    assert row["status"] == "sent"
    assert row["fbtrace_id"] == "TRACE1"
    assert row["http_status"] == 200
    # only one event sent
    assert len(graph.requests) == 1
    body = json.loads(graph.requests[0].content)
    assert body["data"][0]["event_name"] == "CompanyActivated"
    assert "access_token" in body
    assert "test_event_code" not in body


def test_process_milestone_event_sent_with_test_code(monkeypatch):
    monkeypatch.setenv("META_CAPI_TEST_EVENT_CODE", "TEST42")
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "first_punch_in")

    graph = Graph(OK_RESPONSE)
    M.process_milestone_event("first_punch_in:org-1",
                              transport=httpx.MockTransport(graph.handle_request))
    body = json.loads(graph.requests[0].content)
    assert body.get("test_event_code") == "TEST42"


def test_process_milestone_event_failed_non_retryable(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "company_created")

    result = M.process_milestone_event("company_created:org-1",
                                       transport=httpx.MockTransport(Graph(ERR_RESPONSE).handle_request))
    assert result == "failed"
    row = log.rows["company_created:org-1"]
    assert row["status"] == "failed"
    assert row["next_attempt_at"] is None    # gave up (code 100 = non-retryable)


def test_process_milestone_event_failed_retryable_then_sent(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "company_activated")

    graph = Graph(TEMP_ERR, OK_RESPONSE)
    # first attempt fails (retryable)
    r1 = M.process_milestone_event("company_activated:org-1",
                                   transport=httpx.MockTransport(graph.handle_request))
    assert r1 == "failed"
    row = log.rows["company_activated:org-1"]
    assert row["status"] == "failed" and row["next_attempt_at"] is not None   # retry scheduled

    # simulate the retry (force next_attempt_at to now)
    log.rows["company_activated:org-1"]["next_attempt_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    r2 = M.process_milestone_event("company_activated:org-1",
                                   transport=httpx.MockTransport(graph.handle_request))
    assert r2 == "sent" and log.rows["company_activated:org-1"]["status"] == "sent"


def test_process_milestone_event_not_configured_releases(monkeypatch):
    monkeypatch.delenv("META_PIXEL_ID")
    log = FakeLog()
    conn = _make_fake_db(log, identity=None)   # identity not needed; function returns before the query
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    # manually insert a pending row (bypass record_milestone_event's skip)
    log.insert("company_activated:org-1", "CompanyActivated", "org-1", "pending", None, False, None)

    result = M.process_milestone_event("company_activated:org-1")
    assert result is None   # released (settings.enabled is False)


def test_process_milestone_event_returns_none_when_not_due(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    # no row at all
    result = M.process_milestone_event("company_activated:no-such-org")
    assert result is None


# ── schedule_milestone ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_schedule_milestone_is_noop_under_pytest(monkeypatch):
    # _under_pytest() returns True; force=False → no thread started
    started = []
    monkeypatch.setattr(threading, "Thread", lambda **kw: started.append(kw) or type("T", (), {"start": lambda self: None})())
    result = M.schedule_milestone("org-1", "company_activated")
    assert result is False and not started


def test_schedule_milestone_starts_thread_with_force(monkeypatch):
    started = []

    class FakeThread:
        def __init__(self, target, args, name, daemon):
            self.target = target
            started.append(name)

        def start(self):
            pass

    monkeypatch.setattr(threading, "Thread", FakeThread)
    result = M.schedule_milestone("org-1", "company_activated", force=True)
    assert result is True
    assert any("company_activated" in n for n in started)


def test_schedule_milestone_rejects_unknown_milestone():
    assert M.schedule_milestone("org-1", "unknown") is False


# ── tick dispatches milestone vs Purchase ────────────────────────────────────────────────────────────────────────────────
def test_tick_dispatches_milestone_to_process_milestone_event(monkeypatch):
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    monkeypatch.setattr(M, "reconcile_missing", lambda: 0)

    log.insert("company_activated:org-1", "CompanyActivated", "org-1", "pending", None, False, None)
    dispatched = []
    monkeypatch.setattr(M, "process_milestone_event", lambda k, transport=None: dispatched.append(k) or "sent")
    monkeypatch.setattr(M, "process_event", lambda k, transport=None: (_ for _ in ()).throw(AssertionError("Purchase path called")))

    result = M.tick()
    assert "company_activated:org-1" in dispatched
    assert result["sent"] == 1


# ── company_milestones wiring ────────────────────────────────────────────────────────────────────────────────────────────
def test_schedule_capi_is_called_on_company_activated(monkeypatch):
    calls = []
    monkeypatch.setattr(cm, "_schedule_capi", lambda org, ms: calls.append((org, ms)))

    class C:
        rowcount = 1
        def execute(self, *a): pass
        def fetchone(self): return {"cnt": 3}
        def close(self): pass

    class Conn:
        def cursor(self, **_): return C()
        def commit(self): pass
        def rollback(self): pass

    cm.record_staff_added(Conn(), C(), "org-x")
    assert ("org-x", cm.COMPANY_ACTIVATED) in calls


def test_schedule_capi_not_called_when_threshold_not_reached(monkeypatch):
    calls = []
    monkeypatch.setattr(cm, "_schedule_capi", lambda org, ms: calls.append((org, ms)))

    class C:
        rowcount = 1
        def execute(self, *a): pass
        def fetchone(self): return {"cnt": 2}
        def close(self): pass

    class Conn:
        def cursor(self, **_): return C()
        def commit(self): pass
        def rollback(self): pass

    cm.record_staff_added(Conn(), C(), "org-y")
    assert not calls


def test_schedule_capi_is_called_on_first_punch_in(monkeypatch):
    calls = []
    monkeypatch.setattr(cm, "_schedule_capi", lambda org, ms: calls.append((org, ms)))

    class C:
        rowcount = 1
        def execute(self, *a): pass

    class Conn:
        def cursor(self, **_): return C()
        def commit(self): pass
        def rollback(self): pass

    cm.record_punch_in(Conn(), C(), "org-z")
    assert ("org-z", cm.FIRST_PUNCH_IN) in calls


def test_schedule_capi_is_called_on_company_created(monkeypatch):
    calls = []
    monkeypatch.setattr(cm, "_schedule_capi", lambda org, ms: calls.append((org, ms)))

    class C:
        rowcount = 1
        def execute(self, *a): pass

    class Conn:
        def cursor(self, **_): return C()
        def commit(self): pass
        def rollback(self): pass

    result = cm.record_company_created(Conn(), C(), "org-new")
    assert result is True
    assert ("org-new", cm.COMPANY_CREATED) in calls


def test_capi_failure_never_breaks_milestone(monkeypatch):
    """_schedule_capi wraps every error; a crash inside meta_capi.schedule_milestone must not propagate."""
    import importlib
    from services import meta_capi
    # Patch the inner schedule_milestone so it raises; _schedule_capi must catch it.
    monkeypatch.setattr(meta_capi, "schedule_milestone", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("capi down")))

    raised = []
    try:
        cm._schedule_capi("org-safe", cm.FIRST_PUNCH_IN)
    except Exception as e:
        raised.append(e)

    assert not raised   # _schedule_capi swallows the RuntimeError


# ── identity-aware extinfo / madid ──────────────────────────────────────────────────────────────────────────────────────
def test_build_milestone_event_with_identity_populates_extinfo():
    s = M.get_settings()
    identity = {
        "platform": "android", "app_version": "2.0.0", "os_version": "13",
        "device_model": "Samsung S22", "locale": "en_IN", "timezone": "Asia/Kolkata",
        "tracking_enabled": True, "madid": "test-madid-uuid",
        "timezone_abbr": "IST", "carrier": "Airtel", "screen_width": "1080",
        "screen_height": "2340", "screen_density": "480", "cpu_cores": "8",
        "storage_total": "64", "storage_free": "20",
    }
    ev = M.build_milestone_event("org-123", "company_activated", s, 1_700_000_000, identity)
    ei = ev["app_data"]["extinfo"]
    assert len(ei) == 16
    assert ei[0] == "a2"               # Android
    assert ei[4] == "13"               # os_version
    assert ei[6] == "en_IN"            # locale
    assert ei[7] == "IST"              # timezone_abbr
    assert ei[8] == "Airtel"           # carrier
    assert ei[9] == "1080"             # screen_width
    assert ei[10] == "2340"            # screen_height
    assert ei[11] == "480"             # screen_density
    assert ei[12] == "8"               # cpu_cores
    assert ei[13] == "64"              # storage_total
    assert ei[14] == "20"              # storage_free
    assert ei[15] == "Asia/Kolkata"    # timezone (full name)
    assert ev["app_data"]["advertiser_tracking_enabled"] == 1
    assert ev["user_data"]["madid"] == "test-madid-uuid"


def test_build_milestone_event_ios_platform():
    s = M.get_settings()
    ev = M.build_milestone_event("org-x", "company_created", s, 0, {"platform": "ios", "tracking_enabled": False})
    assert ev["app_data"]["extinfo"][0] == "i2"
    assert ev["app_data"]["advertiser_tracking_enabled"] == 0


def test_build_milestone_event_no_madid_when_absent():
    s = M.get_settings()
    ev = M.build_milestone_event("org-x", "company_created", s, 0, {"platform": "android"})
    assert "madid" not in ev["user_data"]


def test_process_milestone_event_no_identity_sets_pending_identity(monkeypatch):
    """When meta_identity is not found yet, the row is set to pending_identity — no attempt counted."""
    log = FakeLog()
    conn = _make_fake_db(log, identity=None)   # simulate no identity row in DB
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-new", "company_created")

    result = M.process_milestone_event("company_created:org-new")
    assert result == "pending_identity"
    row = log.rows["company_created:org-new"]
    assert row["status"] == "pending_identity"
    assert row.get("next_attempt_at") is None   # no retry scheduled — trigger fires when identity arrives
    assert row.get("attempts", 0) == 0           # no attempt consumed


def test_process_milestone_event_uses_identity_from_db(monkeypatch):
    """The identity looked up from meta_identity is passed to build_milestone_event."""
    log = FakeLog()
    identity = dict(_DEFAULT_IDENTITY)
    identity["platform"] = "ios"
    identity["tracking_enabled"] = True
    conn = _make_fake_db(log, identity=identity)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "first_punch_in")

    graph = Graph(OK_RESPONSE)
    M.process_milestone_event("first_punch_in:org-1",
                              transport=httpx.MockTransport(graph.handle_request))
    body = json.loads(graph.requests[0].content)
    ei = body["data"][0]["app_data"]["extinfo"]
    assert ei[0] == "i2"           # iOS platform from identity
    assert ei[8] == "Jio"          # carrier from _DEFAULT_IDENTITY
    assert body["data"][0]["app_data"]["advertiser_tracking_enabled"] == 1


def test_process_milestone_event_meta_response_stores_raw_body(monkeypatch):
    """meta_response_json stores the raw body from Meta, not a summary."""
    log = FakeLog()
    conn = _make_fake_db(log)
    monkeypatch.setattr(M, "get_db_connection", lambda: conn)
    monkeypatch.setattr(M, "return_connection", lambda c: None)
    M.record_milestone_event("org-1", "company_activated")

    M.process_milestone_event("company_activated:org-1",
                              transport=httpx.MockTransport(Graph(OK_RESPONSE).handle_request))
    row = log.rows["company_activated:org-1"]
    assert row["status"] == "sent"
    # meta_response_json is now the raw response body, not a hand-built dict
    raw = row["meta_response_json"]
    assert raw is not None
    parsed = json.loads(raw)
    assert parsed.get("events_received") == 1
    assert parsed.get("fbtrace_id") == "TRACE1"
