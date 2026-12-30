"""Meta Conversions API (CAPI) for app events: the SERVER sends the paid-plan Purchase to Meta.

The phone SDK keeps sending install / app open (and StartTrial / StaffAdded). The company milestones (CompleteRegistration, CompanyActivated,
FirstPunchIn) and the Purchase are sent from here only, so Meta counts each once. The Purchase is sent after a paid order was activated
(client verify call or Razorpay webhook), so it cannot be lost with a closed app, a blocked SDK or an ad blocker.

SPEC FACTS, read on 2026-12-28 from Meta's current documentation (developers.facebook.com/documentation/ads-commerce/conversions-api:
app-events, parameters/app-data, parameters/server-event, parameters/customer-information-parameters, using-the-api):
  * Endpoint: POST https://graph.facebook.com/{API_VERSION}/{DATASET_ID}/events  (the dataset id, formerly "pixel id", NOT the app id;
    the app must be linked to the dataset, one app per dataset). The docs' examples use v27.0 (Graph / Marketing API v27.0 was released
    2026-11-04); each version is supported for at least two years. The version is the setting META_GRAPH_VERSION (default v27.0).
  * Body: {"data": [event, ...], "test_event_code": "TEST123"} (at most 1000 events); the access token is the `access_token` parameter
    (sent here as a top-level body field, never in the URL, so it cannot end up in a log line).
  * test_event_code (top-level, next to `data`): the events show in Events Manager > Test Events. They are NOT dropped: they are real
    events that also count for targeting and measurement, so remove the code for production.
  * action_source must be "app" for app events. event_name, event_time (Unix seconds, GMT; at most 7 DAYS old: if one event of a request
    is older the WHOLE request is rejected) and user_data are required. event_id is optional but required for de-duplication with the
    SDK / App Events API (same event_id AND event_name; matching events within 48 hours count once).
  * app_data is required for app events: advertiser_tracking_enabled (0 / 1, the iOS 14.5+ App Tracking Transparency answer; required),
    extinfo (required; ordered array, every position present, "" for a missing value) and application_tracking_enabled (0 / 1; the
    pages disagree whether it is required, so it is always sent).
  * extinfo, 16 positions: 0 version ("a2" Android, "i2" iOS; required), 1 app package name, 2 short version, 3 long version, 4 OS version
    (required), 5 device model, 6 locale, 7 time zone abbreviation, 8 carrier, 9 screen width, 10 screen height, 11 screen density,
    12 CPU cores, 13 external storage GB, 14 free external storage GB, 15 device time zone name.
  * user_data: anon_id (the app install id; app events only; NEVER hashed) and madid (Android advertising id / iOS IDFA; never hashed;
    sent only when the user allows ad tracking and the id is not all zeros, see usable_madid) identify the install. em and ph are SHA-256 of the normalised value, as a string or a list of strings:
    em = trim + lower-case; ph = digits only, WITH the country code, no leading zeros (e.g. 919876543210). external_id: any advertiser
    id, hashing recommended (not required), same format as in the other channels. client_ip_address / client_user_agent are never hashed.
  * Purchase custom_data: value (number) and currency (ISO 4217, upper case). Extra keys are allowed.
  * Success response: {"events_received": n, "messages": [...], "fbtrace_id": "..."}.
  * Error response (Graph API): {"error": {"message", "type", "code", "error_subcode", "fbtrace_id", ...}}. Retry (temporary): codes
    1, 2, 4, 17, 341, 368. Fix first: 190 / 102 (token), 3, 10, 200-299 (permissions).

NOT VERIFIED (coded defensively, check on the first Test Events run):
  * Whether a request without client_ip_address and without madid / advertiser id still matches an install; this module sends anon_id +
    hashed external_id (and em / ph only when META_CAPI_SEND_PII=1). The server has no client IP at payment time.
  * The exact error body of a rejected CAPI request, and whether a rejected batch can come back as HTTP 200 (one source says so): the
    body is always inspected (an "error" key, or events_received == 0, is a failure, whatever the HTTP status).
  * Meta's retry advice for codes 32, 613, 100 (not in the docs read): 32 / 613 (rate limits) are retried, 100 (invalid parameter)
    and every other 4xx are final.
  * Whether the Android advertiser_tracking_enabled flag may be 1 without an ATT-style prompt (the app reports tracking_enabled).

SETTINGS (environment, read on every call):
  META_PIXEL_ID, META_ACCESS_TOKEN   both set = enabled (a system-user token of the dataset; a SECRET). Otherwise every paid order is
                                     still logged in meta_event_log with status 'skipped' and last_error 'meta_not_configured'.
  META_CAPI_TEST_EVENT_CODE          optional; adds test_event_code to every request.
  META_CAPI_SEND_PII                 1 = also send SHA-256 em / ph of the buyer (default 0: never sent).
  META_GRAPH_VERSION                 Graph API version (default v27.0).
  META_CAPI_SCHEDULER                0 = this instance does not run the retry tick (default on; pytest never starts it).
  META_CAPI_RETRY_INTERVAL           seconds between retry ticks (default 60).

FLOW: gen_payment_functions.track_purchase_for_result -> schedule_purchase (a daemon thread: the payment response never waits and never
fails) -> record_purchase (INSERT ... ON CONFLICT (event_key) DO NOTHING: one row per order, exactly once however many paths fire)
-> process_event (claims the row with a lease, sends, writes sent / failed). The retry tick re-sends due rows and records activated
orders whose hook never ran (a crash between the commit and the hook). Several instances may run the tick: a row is claimed
atomically (FOR UPDATE SKIP LOCKED + a lease), and Meta de-duplicates a re-send by event_id.

Row life: pending (to send) -> sent | failed. failed with next_attempt_at set = a retry is due (exponential backoff 1, 2, 4 ... minutes,
capped at 6 hours); failed with next_attempt_at NULL = gave up (after MAX_ATTEMPTS, a final error, or an event older than 6.5 days).
skipped = nothing was sent on purpose (last_error says why). Nothing in this module raises into the payment path.
"""
import asyncio
import hashlib
import logging
import os
import re
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import httpx
from psycopg2.extras import RealDictCursor

from core_functions.db_function import get_db_connection, return_connection

logger = logging.getLogger("meta_capi")

GRAPH_HOST = "https://graph.facebook.com"
DEFAULT_GRAPH_VERSION = "v27.0"
EVENT_PURCHASE = "Purchase"
HTTP_TIMEOUT_SECONDS = 10.0
MAX_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600
LEASE_SECONDS = 300                           # a claimed row is not claimed again for this long (a crashed worker's row is retried after it)
MAX_EVENT_AGE = timedelta(days=6, hours=12)   # Meta rejects a request holding an event older than 7 days
TICK_BATCH = 25
DEFAULT_INTERVAL_SECONDS = 60.0
RECONCILE_WINDOW_HOURS = 48
RECONCILE_MIN_AGE_MINUTES = 2                 # give the payment hook the first go at a fresh order
RECONCILE_BATCH = 50
_MAX_ERROR_CHARS = 500

# Graph error codes worth retrying: temporary (1, 2), rate limits (4, 17, 32, 341, 613), temporary block (368), bad / expired token (102, 190:
# the operator can fix the token and the event is still inside Meta's 7 day window).
RETRYABLE_CODES = {1, 2, 4, 17, 32, 341, 368, 613, 102, 190}

SKIP_NOT_CONFIGURED = "meta_not_configured"
SKIP_NO_IDENTITY = "no_meta_identity"
SKIP_ZERO_VALUE = "zero_value"
SKIP_ACCOUNT_DELETED = "account_deleted"

# Milestone → Meta event name (must stay in sync with the company_milestone CHECK constraint)
MILESTONE_EVENT_MAP: Dict[str, str] = {
    "company_created":   "CompleteRegistration",
    "company_activated": "CompanyActivated",
    "first_punch_in":    "FirstPunchIn",
}
_EVENT_TO_MILESTONE: Dict[str, str] = {v: k for k, v in MILESTONE_EVENT_MAP.items()}
_MILESTONE_EVENTS: frozenset = frozenset(MILESTONE_EVENT_MAP.values())


# ═══════════════════════════════ 1. settings ═══════════════════════════════
def _flag_on(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    pixel_id: str = ""
    access_token: str = ""
    test_event_code: str = ""
    send_pii: bool = False
    graph_version: str = DEFAULT_GRAPH_VERSION

    @property
    def enabled(self) -> bool:
        return bool(self.pixel_id and self.access_token)


def get_settings() -> Settings:
    version = (os.getenv("META_GRAPH_VERSION") or "").strip() or DEFAULT_GRAPH_VERSION
    if not re.fullmatch(r"v\d+\.\d+", version):
        version = DEFAULT_GRAPH_VERSION
    return Settings(
        pixel_id=(os.getenv("META_PIXEL_ID") or "").strip(),
        access_token=(os.getenv("META_ACCESS_TOKEN") or "").strip(),
        test_event_code=(os.getenv("META_CAPI_TEST_EVENT_CODE") or "").strip(),
        send_pii=_flag_on(os.getenv("META_CAPI_SEND_PII")),
        graph_version=version,
    )


# ═══════════════════════════════ 2. normalisation and hashing ═══════════════════════════════
def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalise_email(value: Any) -> Optional[str]:
    """trim + lower-case; None when it is not an address (or is the anonymised placeholder of a deleted user)."""
    text = str(value or "").strip().lower()
    if "@" not in text or text.endswith(".invalid"):
        return None
    return text


def normalise_phone(value: Any) -> Optional[str]:
    """Digits only, with the country code, no leading zeros. A 10 digit number is an Indian mobile: the 91 prefix is added (users.mobile_number
    is stored WITH it). None when there is nothing usable (or the anonymised placeholder of a deleted user)."""
    raw = str(value or "")
    if raw.startswith("deleted-"):
        return None
    digits = re.sub(r"\D", "", raw).lstrip("0")
    if len(digits) == 10:
        digits = "91" + digits
    return digits if len(digits) >= 11 else None


def hash_email(value: Any) -> Optional[str]:
    text = normalise_email(value)
    return sha256_hex(text) if text else None


def hash_phone(value: Any) -> Optional[str]:
    digits = normalise_phone(value)
    return sha256_hex(digits) if digits else None


def hash_external_id(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    return sha256_hex(text) if text else None


# ═══════════════════════════════ 3. the request ═══════════════════════════════
def _to_epoch(moment: Optional[datetime]) -> int:
    """Unix seconds of a database timestamp (naive values are UTC: every connection runs with timezone=UTC)."""
    if moment is None:
        return int(datetime.now(timezone.utc).timestamp())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


def _num(value: Any) -> float:
    try:
        return round(float(Decimal(str(value))), 2)
    except (InvalidOperation, ValueError, TypeError):
        return 0.0


def usable_madid(identity: Dict[str, Any]) -> Optional[str]:
    """The advertising id (Android GAID / iOS IDFA) to send as user_data.madid: only when the user allows ad tracking
    (tracking_enabled) and it is a real id (an all-zero id is what the OS returns when the user opted out). Never hashed, never logged."""
    if not identity.get("tracking_enabled"):
        return None
    madid = (identity.get("madid") or "").strip()
    if not madid or not madid.replace("-", "").strip("0"):
        return None
    return madid


def build_extinfo(identity: Dict[str, Any], package: str) -> List[str]:
    """The 16 position extinfo array (see the header)."""
    platform = (identity.get("platform") or "").lower()
    version = identity.get("app_version") or ""
    row = [""] * 16
    row[0] = "i2" if platform == "ios" else "a2"
    row[1] = package or ""
    row[2] = version
    row[3] = version
    row[4] = identity.get("os_version") or ""
    row[5] = identity.get("device_model") or ""
    row[6] = identity.get("locale") or ""
    row[7] = identity.get("timezone_abbr") or ""
    row[8] = identity.get("carrier") or ""
    row[9] = identity.get("screen_width") or ""
    row[10] = identity.get("screen_height") or ""
    row[11] = identity.get("screen_density") or ""
    row[12] = identity.get("cpu_cores") or ""
    row[13] = identity.get("storage_total") or ""
    row[14] = identity.get("storage_free") or ""
    row[15] = identity.get("timezone") or ""
    return [str(item) for item in row]


def build_event(ctx: Dict[str, Any], identity: Dict[str, Any], settings: Settings, contact: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One Purchase event. `ctx` = event_key, value, currency, user_id, event_time (epoch), plan_name, purchase_mode, razorpay_order_id.
    `contact` (users.email / mobile_number) is used ONLY when settings.send_pii."""
    from utils import branding
    user_data: Dict[str, Any] = {"anon_id": identity["anon_id"]}
    madid = usable_madid(identity)
    if madid:
        user_data["madid"] = madid
    external = hash_external_id(ctx.get("user_id"))
    if external:
        user_data["external_id"] = [external]
    if settings.send_pii and contact:
        email, phone = hash_email(contact.get("email")), hash_phone(contact.get("mobile_number"))
        if email:
            user_data["em"] = [email]
        if phone:
            user_data["ph"] = [phone]
    custom: Dict[str, Any] = {"value": _num(ctx["value"]), "currency": (ctx.get("currency") or "INR").upper()}
    if ctx.get("plan_name"):
        custom["plan"] = ctx["plan_name"]
    if ctx.get("purchase_mode"):
        custom["purchase_mode"] = ctx["purchase_mode"]
    if ctx.get("razorpay_order_id"):
        custom["order_id"] = ctx["razorpay_order_id"]
    return {
        "event_name": EVENT_PURCHASE,
        "event_time": int(ctx["event_time"]),
        "event_id": ctx["event_key"],
        "action_source": "app",
        "user_data": user_data,
        "custom_data": custom,
        "app_data": {
            "advertiser_tracking_enabled": 1 if identity.get("tracking_enabled") else 0,
            "application_tracking_enabled": 1,
            "extinfo": build_extinfo(identity, branding.app_id()),
        },
    }


def build_request_body(event: Dict[str, Any], settings: Settings) -> Dict[str, Any]:
    body: Dict[str, Any] = {"data": [event], "access_token": settings.access_token}
    if settings.test_event_code:
        body["test_event_code"] = settings.test_event_code
    return body


def events_url(settings: Settings) -> str:
    return f"{GRAPH_HOST}/{settings.graph_version}/{settings.pixel_id}/events"


# ═══════════════════════════════ 4. sending ═══════════════════════════════
@dataclass
class SendResult:
    ok: bool
    retryable: bool = False
    error: Optional[str] = None
    fbtrace_id: Optional[str] = None
    http_status: Optional[int] = None
    raw_response: Optional[str] = None    # full scrubbed response body from Meta (stored in meta_response_json)


def _scrub(text: str, settings: Settings) -> str:
    if settings.access_token:
        text = text.replace(settings.access_token, "***")
    return text[:_MAX_ERROR_CHARS]


def send_to_meta(body: Dict[str, Any], settings: Settings, transport: Optional[httpx.BaseTransport] = None,
                 timeout: float = HTTP_TIMEOUT_SECONDS) -> SendResult:
    """POST one request. Never raises. `transport` is for tests (httpx.MockTransport)."""
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            response = client.post(events_url(settings), json=body)
    except Exception as exc:
        return SendResult(False, True, _scrub("network: %s: %s" % (type(exc).__name__, exc), settings))
    raw = _scrub(response.text, settings)[:4000]
    try:
        data = response.json()
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    status = response.status_code
    trace = data.get("fbtrace_id")
    error = data.get("error") if isinstance(data.get("error"), dict) else None
    if error is not None:
        code = error.get("code")
        trace = error.get("fbtrace_id") or trace
        message = "HTTP %s code %s subcode %s: %s" % (status, code, error.get("error_subcode"), error.get("message"))
        retry = status >= 500 or status == 429 or code in RETRYABLE_CODES
        return SendResult(False, retry, _scrub(message, settings), trace, status, raw)
    if status >= 500 or status == 429:
        return SendResult(False, True, _scrub("HTTP %s: %s" % (status, response.text), settings), trace, status, raw)
    if status >= 400:
        return SendResult(False, False, _scrub("HTTP %s: %s" % (status, response.text), settings), trace, status, raw)
    if data.get("events_received") == 0:
        return SendResult(False, False, _scrub("Meta received 0 events: %s" % (data.get("messages"),), settings), trace, status, raw)
    return SendResult(True, False, None, trace, status, raw)


def backoff_seconds(attempts_done: int) -> int:
    """Wait before the next try, after `attempts_done` failed tries: 60, 120, 240 ... capped at 6 hours."""
    return min(BACKOFF_BASE_SECONDS * (2 ** max(0, attempts_done - 1)), BACKOFF_MAX_SECONDS)


# ═══════════════════════════════ 5. the log table ═══════════════════════════════
_DUE = ("((status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= now())) "
        "OR (status = 'failed' AND next_attempt_at IS NOT NULL AND next_attempt_at <= now()))")

_ORDER_SQL = """
    SELECT o.id AS order_id, o.user_id, o.org_id, o.razorpay_order_id, o.purchase_mode, o.currency, o.amount,
           o.base_amount AS order_base_amount, o.activated_at,
           (SELECT p.plan_name FROM gen_plans p WHERE p.plan_id = o.plan_id LIMIT 1) AS plan_name,
           (SELECT i.base_amount FROM gen_invoices i WHERE i.razorpay_order_id = o.razorpay_order_id ORDER BY i.id LIMIT 1) AS invoice_base_amount,
           (SELECT i.payment_date FROM gen_invoices i WHERE i.razorpay_order_id = o.razorpay_order_id ORDER BY i.id LIMIT 1) AS payment_date
    FROM gen_orders o WHERE {where}
"""


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


def load_order(cursor, razorpay_order_id: Optional[str] = None, order_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The order with what the event needs. value = the amount WITHOUT GST: the invoice's base_amount, else the order's base_amount,
    else (an order older than the price snapshot) the total with the GST taken out."""
    if razorpay_order_id is not None:
        cursor.execute(_ORDER_SQL.format(where="o.razorpay_order_id = %s"), (razorpay_order_id,))
    else:
        cursor.execute(_ORDER_SQL.format(where="o.id = %s"), (order_id,))
    row = cursor.fetchone()
    if not row:
        return None
    value = row.get("invoice_base_amount")
    if value is None:
        value = row.get("order_base_amount")
    if value is None:
        from core_functions import pricing
        value = pricing.legacy_split_from_total(row.get("amount") or 0)["base"]
    row = dict(row)
    row["value"] = value
    row["event_time_at"] = row.get("payment_date") or row.get("activated_at")
    return row


def _event_key(order_id: int) -> str:
    return "purchase:%s" % order_id


def record_purchase(razorpay_order_id: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Write the meta_event_log row of a paid order (own connection, own transaction). Returns the event_key (also when the row already
    existed: the caller then still tries to send; the claim keeps it to once) or None when there is nothing to record."""
    settings = settings or get_settings()
    conn = get_db_connection()
    try:
        cursor = _cursor(conn)
        order = load_order(cursor, razorpay_order_id=razorpay_order_id)
        if not order:
            conn.rollback()
            logger.warning("meta_capi: order %s not found", razorpay_order_id)
            return None
        key = _event_key(order["order_id"])
        value = Decimal(str(order["value"] or 0))
        skip = None
        if not settings.enabled:
            skip = SKIP_NOT_CONFIGURED
        elif value <= 0:
            skip = SKIP_ZERO_VALUE
        else:
            cursor.execute("SELECT 1 AS ok FROM meta_identity WHERE user_id = %s", (order["user_id"],))
            if not cursor.fetchone():
                skip = SKIP_NO_IDENTITY
        cursor.execute(
            """INSERT INTO meta_event_log (event_key, event_name, order_id, user_id, org_id, value, currency, status, last_error)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (event_key) DO NOTHING""",
            (key, EVENT_PURCHASE, order["order_id"], order["user_id"], order["org_id"], value,
             (order.get("currency") or "INR").upper()[:3], "skipped" if skip else "pending", skip),
        )
        conn.commit()
        return key
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        return_connection(conn)


def _claim(cursor, event_key: str) -> Optional[Dict[str, Any]]:
    """Take the row if it is due: pushes next_attempt_at out by the lease, so a second worker / the next tick skips it."""
    cursor.execute(
        """UPDATE meta_event_log SET next_attempt_at = now() + (%s * interval '1 second')
           WHERE id = (SELECT id FROM meta_event_log WHERE event_key = %s AND """ + _DUE + """ FOR UPDATE SKIP LOCKED)
           RETURNING id, event_key, event_name, order_id, user_id, org_id, value, currency, status, attempts, created_at""",
        (LEASE_SECONDS, event_key),
    )
    return cursor.fetchone()


def _finish(conn, row_id: int, *, status: str, attempts: int, error: Optional[str], fbtrace_id: Optional[str],
            retry_in: Optional[int] = None, http_status: Optional[int] = None,
            meta_response_json: Optional[str] = None) -> None:
    cursor = _cursor(conn)
    if status == "sent":
        cursor.execute(
            "UPDATE meta_event_log SET status = 'sent', attempts = %s, fbtrace_id = %s, last_error = NULL, "
            "next_attempt_at = NULL, sent_at = now(), updated_at = now(), "
            "http_status = %s, meta_response_json = %s::jsonb WHERE id = %s",
            (attempts, fbtrace_id, http_status, meta_response_json, row_id))
    elif status == "skipped":
        cursor.execute(
            "UPDATE meta_event_log SET status = 'skipped', last_error = %s, next_attempt_at = NULL, updated_at = now() "
            "WHERE id = %s", (error, row_id))
    else:
        cursor.execute(
            "UPDATE meta_event_log SET status = 'failed', attempts = %s, last_error = %s, "
            "fbtrace_id = COALESCE(%s, fbtrace_id), updated_at = now(), "
            "http_status = %s, meta_response_json = %s::jsonb, "
            "next_attempt_at = CASE WHEN %s::int IS NULL THEN NULL ELSE now() + (%s::int * interval '1 second') END "
            "WHERE id = %s",
            (attempts, error, fbtrace_id, http_status, meta_response_json, retry_in, retry_in, row_id))
    conn.commit()


def _release(conn, row_id: int, seconds: int) -> None:
    """Put a claimed row back without counting an attempt (Meta not configured right now)."""
    _cursor(conn).execute(
        "UPDATE meta_event_log SET next_attempt_at = now() + (%s * interval '1 second') WHERE id = %s", (seconds, row_id))
    conn.commit()


def _set_pending_identity(conn, row_id: int) -> None:
    """Mark a milestone row as waiting for the app to send device identity. No attempt is counted."""
    _cursor(conn).execute(
        "UPDATE meta_event_log SET status = 'pending_identity', next_attempt_at = NULL, updated_at = now() WHERE id = %s",
        (row_id,))
    conn.commit()


def process_event(event_key: str, transport: Optional[httpx.BaseTransport] = None) -> Optional[str]:
    """Send one logged event if it is due. Returns the new status ('sent' / 'failed' / 'skipped'), or None when it was not due, already
    claimed by another worker or not sent now. Never raises."""
    conn = None
    try:
        settings = get_settings()
        conn = get_db_connection()
        cursor = _cursor(conn)
        row = _claim(cursor, event_key)
        conn.commit()
        if not row:
            return None
        if not settings.enabled:
            _release(conn, row["id"], 3600)
            return None
        attempts = int(row.get("attempts") or 0) + 1

        order = load_order(cursor, order_id=row["order_id"])
        identity = None
        if row.get("user_id"):
            cursor.execute("SELECT * FROM meta_identity WHERE user_id = %s", (row["user_id"],))
            identity = cursor.fetchone()
        if not order or not identity:
            _finish(conn, row["id"], status="skipped", attempts=attempts, fbtrace_id=None,
                    error=SKIP_NO_IDENTITY if order else "order_not_found")
            return "skipped"
        event_time = _to_epoch(order["event_time_at"])
        if datetime.now(timezone.utc).timestamp() - event_time > MAX_EVENT_AGE.total_seconds():
            _finish(conn, row["id"], status="failed", attempts=attempts, fbtrace_id=None,
                    error="event older than 6.5 days: Meta no longer accepts it")
            return "failed"
        contact = None
        if settings.send_pii:
            cursor.execute("SELECT email, mobile_number FROM users WHERE user_id = %s", (row["user_id"],))
            contact = cursor.fetchone()
        ctx = {"event_key": row["event_key"], "value": row["value"], "currency": row["currency"], "user_id": row["user_id"],
               "event_time": event_time, "plan_name": order.get("plan_name"), "purchase_mode": order.get("purchase_mode"),
               "razorpay_order_id": order.get("razorpay_order_id")}
        body = build_request_body(build_event(ctx, dict(identity), settings, contact), settings)
        result = send_to_meta(body, settings, transport=transport)
        if result.ok:
            _finish(conn, row["id"], status="sent", attempts=attempts, error=None,
                    fbtrace_id=result.fbtrace_id, http_status=result.http_status,
                    meta_response_json=result.raw_response)
            logger.info("meta_capi: %s sent (fbtrace_id %s)", event_key, result.fbtrace_id)
            return "sent"
        give_up = (not result.retryable) or attempts >= MAX_ATTEMPTS
        _finish(conn, row["id"], status="failed", attempts=attempts, error=result.error,
                fbtrace_id=result.fbtrace_id, retry_in=None if give_up else backoff_seconds(attempts),
                http_status=result.http_status, meta_response_json=result.raw_response)
        logger.warning("meta_capi: %s failed (attempt %s, %s): %s", event_key, attempts,
                       "gave up" if give_up else "will retry", result.error)
        return "failed"
    except Exception:
        logger.exception("meta_capi: processing %s failed", event_key)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            return_connection(conn)


# ═══════════════════════════════ 6. entry points ═══════════════════════════════
def _under_pytest() -> bool:
    return "pytest" in sys.modules


def record_and_send(razorpay_order_id: str, transport: Optional[httpx.BaseTransport] = None) -> None:
    """Body of the background thread. Never raises."""
    try:
        key = record_purchase(razorpay_order_id)
        if key:
            process_event(key, transport=transport)
    except Exception:
        logger.exception("meta_capi: could not record / send the Purchase of order %s (the retry tick picks it up if it was recorded)",
                         razorpay_order_id)


def schedule_purchase(razorpay_order_id: str, force: bool = False) -> bool:
    """Called after the commit of an ACTIVATED paid order. Starts a daemon thread and returns at once; never raises, never blocks.
    A no-op under pytest unless `force` (the payment tests must not reach a database)."""
    try:
        if not razorpay_order_id or (_under_pytest() and not force):
            return False
        threading.Thread(target=record_and_send, args=(razorpay_order_id,), name="meta-capi", daemon=True).start()
        return True
    except Exception:
        logger.exception("meta_capi: could not start the sender for order %s", razorpay_order_id)
        return False


# ═══════════════════════════════ 7. milestone events ════════════════════════════════
def _milestone_event_key(org_id: str, milestone: str) -> str:
    return f"{milestone}:{org_id}"


def build_milestone_event(org_id: str, milestone: str, settings: Settings, event_time: int,
                          identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """CAPI event for a company-level milestone. Uses the company owner's meta_identity for app_data/user_data
    when available. No personal data: only a hashed org_id as external_id, plus madid (never hashed) if permitted."""
    from utils import branding
    user_data: Dict[str, Any] = {}
    ext = hash_external_id(org_id)
    if ext:
        user_data["external_id"] = [ext]
    if identity:
        madid = usable_madid(identity)
        if madid:
            user_data["madid"] = madid
        app_data: Dict[str, Any] = {
            "advertiser_tracking_enabled": 1 if identity.get("tracking_enabled") else 0,
            "application_tracking_enabled": 1,
            "extinfo": build_extinfo(identity, branding.app_id()),
        }
    else:
        app_data = {"advertiser_tracking_enabled": 0, "application_tracking_enabled": 1, "extinfo": [""] * 16}
    return {
        "event_name": MILESTONE_EVENT_MAP[milestone],
        "event_time": event_time,
        "event_id": _milestone_event_key(org_id, milestone),
        "action_source": "app",
        "user_data": user_data,
        "app_data": app_data,
    }


def record_milestone_event(org_id: str, milestone: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Write the meta_event_log row for a company milestone (own connection, own transaction).
    Returns the event_key (also when the row already existed) or None on a programming error.
    INSERT ... ON CONFLICT DO NOTHING: exactly one row per milestone per company, however many calls race."""
    import json as _json
    settings = settings or get_settings()
    if milestone not in MILESTONE_EVENT_MAP:
        logger.warning("meta_capi: unknown milestone %r; not logged", milestone)
        return None
    event_key = _milestone_event_key(org_id, milestone)
    skip = None if settings.enabled else SKIP_NOT_CONFIGURED
    event_time = int(datetime.now(timezone.utc).timestamp())
    payload: Optional[str] = None
    if settings.enabled:
        payload = _json.dumps({"data": [build_milestone_event(org_id, milestone, settings, event_time)]})
    conn = get_db_connection()
    try:
        cursor = _cursor(conn)
        cursor.execute(
            """INSERT INTO meta_event_log
                 (event_key, event_name, org_id, status, last_error, test_event, payload_json, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, now())
               ON CONFLICT (event_key) DO NOTHING""",
            (event_key, MILESTONE_EVENT_MAP[milestone], org_id,
             "skipped" if skip else "pending", skip,
             bool(settings.test_event_code), payload),
        )
        conn.commit()
        return event_key
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        return_connection(conn)


def process_milestone_event(event_key: str, transport: Optional[httpx.BaseTransport] = None) -> Optional[str]:
    """Send one logged milestone event if it is due. Returns the new status or None when nothing was done.
    Never raises."""
    conn = None
    try:
        settings = get_settings()
        conn = get_db_connection()
        cursor = _cursor(conn)
        row = _claim(cursor, event_key)
        conn.commit()
        if not row:
            return None
        if not settings.enabled:
            _release(conn, row["id"], 3600)
            return None
        milestone = _EVENT_TO_MILESTONE.get(row.get("event_name", ""))
        if not milestone or not row.get("org_id"):
            _finish(conn, row["id"], status="skipped", attempts=1, error="unknown_milestone", fbtrace_id=None)
            return "skipped"
        # Check identity BEFORE counting an attempt: if identity is missing the row waits at
        # pending_identity (no attempt consumed) until the app calls POST /attribution/meta-identity,
        # which resets it to pending and triggers immediate sending.
        # org_id is the company id, a different uuid from the owner's user_id: the owner is org_info.parent_id.
        cursor.execute(
            "SELECT mi.* FROM meta_identity mi JOIN org_info o ON o.parent_id = mi.user_id "
            "WHERE o.org_id = %s ORDER BY mi.updated_at DESC LIMIT 1", (row["org_id"],))
        identity_row = cursor.fetchone()
        if identity_row is None:
            _set_pending_identity(conn, row["id"])
            logger.info("meta_capi: %s set to pending_identity — waiting for app identity (org %s)", event_key, row["org_id"])
            return "pending_identity"
        attempts = int(row.get("attempts") or 0) + 1
        event_time = _to_epoch(row.get("created_at"))
        if datetime.now(timezone.utc).timestamp() - event_time > MAX_EVENT_AGE.total_seconds():
            _finish(conn, row["id"], status="failed", attempts=attempts, fbtrace_id=None,
                    error="event older than 6.5 days: Meta no longer accepts it")
            return "failed"
        event = build_milestone_event(row["org_id"], milestone, settings, event_time, dict(identity_row))
        body = build_request_body(event, settings)
        result = send_to_meta(body, settings, transport=transport)
        if result.ok:
            _finish(conn, row["id"], status="sent", attempts=attempts, error=None,
                    fbtrace_id=result.fbtrace_id, http_status=result.http_status,
                    meta_response_json=result.raw_response)
            logger.info("meta_capi: %s sent (fbtrace_id %s)", event_key, result.fbtrace_id)
            return "sent"
        give_up = (not result.retryable) or attempts >= MAX_ATTEMPTS
        _finish(conn, row["id"], status="failed", attempts=attempts, error=result.error,
                fbtrace_id=result.fbtrace_id,
                retry_in=None if give_up else backoff_seconds(attempts),
                http_status=result.http_status, meta_response_json=result.raw_response)
        logger.warning("meta_capi: %s failed (attempt %s, %s): %s", event_key, attempts,
                       "gave up" if give_up else "will retry", result.error)
        return "failed"
    except Exception:
        logger.exception("meta_capi: processing milestone %s failed", event_key)
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn is not None:
            return_connection(conn)


def _record_and_send_milestone(org_id: str, milestone: str) -> None:
    """Body of the milestone background thread. Never raises."""
    try:
        key = record_milestone_event(org_id, milestone)
        if key:
            process_milestone_event(key)
    except Exception:
        logger.exception("meta_capi: could not record/send milestone %s for org %s", milestone, org_id)


def schedule_milestone(org_id: str, milestone: str, force: bool = False) -> bool:
    """Called after a milestone is claimed. Starts a daemon thread; never raises, never blocks.
    A no-op under pytest unless `force` (tests that reach a database pass force=True)."""
    try:
        if not org_id or milestone not in MILESTONE_EVENT_MAP or (_under_pytest() and not force):
            return False
        threading.Thread(target=_record_and_send_milestone, args=(org_id, milestone),
                         name=f"meta-milestone-{milestone}", daemon=True).start()
        return True
    except Exception:
        logger.exception("meta_capi: could not start the sender for milestone %s org %s", milestone, org_id)
        return False


def trigger_pending_identity_for_user(user_id: str, transport: Optional[httpx.BaseTransport] = None) -> int:
    """Called after meta_identity is saved for user_id: resets the pending_identity milestone rows of the companies this user
    owns (org_info.parent_id = user_id) to pending and attempts to send them immediately. Returns the count of rows sent.
    Never raises; designed to run in a background thread."""
    if not user_id:
        return 0
    conn = get_db_connection()
    try:
        cursor = _cursor(conn)
        cursor.execute(
            """UPDATE meta_event_log
               SET status = 'pending', next_attempt_at = NULL, updated_at = now()
               WHERE status = 'pending_identity'
                 AND org_id IN (SELECT o.org_id FROM org_info o WHERE o.parent_id = %s)
               RETURNING event_key, event_name""",
            (user_id,),
        )
        rows = [(r["event_key"], r["event_name"]) for r in cursor.fetchall()]
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.exception("meta_capi: trigger_pending_identity failed for user %s", user_id)
        return_connection(conn)
        return 0
    return_connection(conn)
    sent = 0
    for key, name in rows:
        try:
            if name in _MILESTONE_EVENTS:
                status = process_milestone_event(key, transport=transport)
                if status == "sent":
                    sent += 1
                    logger.info("meta_capi: pending_identity row %s sent after identity arrived", key)
        except Exception:
            logger.exception("meta_capi: could not process pending_identity row %s", key)
    return sent


# ═══════════════════════════════ 8. retry tick ═══════════════════════════════
def reconcile_missing() -> int:
    """Record activated orders (last 48 h, older than 2 minutes) that have no log row: the hook never ran (crash, restart). Returns how many."""
    conn = get_db_connection()
    try:
        cursor = _cursor(conn)
        cursor.execute(
            """SELECT o.razorpay_order_id FROM gen_orders o
               WHERE o.status = 'PAID' AND o.activated_at IS NOT NULL
                 AND o.activated_at >= now() - (%s * interval '1 hour') AND o.activated_at <= now() - (%s * interval '1 minute')
                 AND NOT EXISTS (SELECT 1 FROM meta_event_log m WHERE m.event_key = 'purchase:' || o.id::text)
               ORDER BY o.activated_at LIMIT %s""",
            (RECONCILE_WINDOW_HOURS, RECONCILE_MIN_AGE_MINUTES, RECONCILE_BATCH),
        )
        ids = [r["razorpay_order_id"] for r in cursor.fetchall() if r.get("razorpay_order_id")]
        conn.rollback()
    finally:
        return_connection(conn)
    done = 0
    for rid in ids:
        try:
            if record_purchase(rid):
                done += 1
        except Exception:
            logger.exception("meta_capi: reconcile failed for order %s", rid)
    return done


def tick(transport: Optional[httpx.BaseTransport] = None) -> Dict[str, int]:
    """One retry pass: record missed orders, then send every due row. Never raises."""
    out = {"recorded": 0, "sent": 0, "failed": 0, "skipped": 0}
    try:
        out["recorded"] = reconcile_missing()
        conn = get_db_connection()
        try:
            cursor = _cursor(conn)
            cursor.execute(
                "SELECT event_key, event_name FROM meta_event_log WHERE " + _DUE + " ORDER BY id LIMIT %s",
                (TICK_BATCH,),
            )
            rows = [(r["event_key"], r["event_name"]) for r in cursor.fetchall()]
            conn.rollback()
        finally:
            return_connection(conn)
        for key, name in rows:
            if name in _MILESTONE_EVENTS:
                status = process_milestone_event(key, transport=transport)
            else:
                status = process_event(key, transport=transport)
            if status in out:
                out[status] += 1
    except Exception:
        logger.exception("meta_capi: retry tick failed")
    return out


def scheduler_enabled() -> bool:
    return (os.getenv("META_CAPI_SCHEDULER") or "").strip().lower() not in ("0", "false", "off", "no")


def scheduler_interval() -> float:
    try:
        value = float((os.getenv("META_CAPI_RETRY_INTERVAL") or "").strip())
    except ValueError:
        return DEFAULT_INTERVAL_SECONDS
    return value if value >= 1 else DEFAULT_INTERVAL_SECONDS


async def scheduler_loop(interval: Optional[float] = None) -> None:
    interval = interval or scheduler_interval()
    logger.info("meta_capi: retry scheduler started (every %ss)", interval)
    while True:
        try:
            await asyncio.to_thread(tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("meta_capi: scheduler tick failed")
        await asyncio.sleep(interval)


_scheduler_task: Optional["asyncio.Task"] = None


def start_scheduler(force: bool = False) -> Optional["asyncio.Task"]:
    """App start-up hook. Off when META_CAPI_SCHEDULER=0, and never under pytest unless `force`. A second call returns the running task."""
    global _scheduler_task
    if not force and (not scheduler_enabled() or _under_pytest()):
        logger.info("meta_capi: retry scheduler is off")
        return None
    if _scheduler_task is not None and not _scheduler_task.done():
        return _scheduler_task
    _scheduler_task = asyncio.get_running_loop().create_task(scheduler_loop())
    return _scheduler_task


async def stop_scheduler() -> None:
    global _scheduler_task
    task, _scheduler_task = _scheduler_task, None
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
