"""Marketing broadcasts: the Clockyn team writes a message in the operator console, picks an audience with filters and sends it now
or schedules it. It reaches customers as an in-app inbox entry and a push notification (optional picture, optional link). Read /
unread is tracked per recipient. Editing a SENT message re-sends the push to the SAME recipients (they become unread again); deleting
removes it from the app. NOT the organisation-level "announcement" feature (admin -> own staff): everything here starts with `broadcast`.

Tables: `broadcast` and `broadcast_recipient` (migrations/043_broadcasts.sql). The contract (shapes of requests / responses) is
described in the module docstrings of router/gen_broadcast.py (operator) and router/broadcast.py (app).

Layout of this module
  1. pure functions (no database, no network): filter validation `normalise_filters`, the audience SQL builder
     `build_audience_query`, content validation, the state machine `plan_create` / `plan_update`, `push_status_for`.
  2. operator side (`op_*`): filter options, audience preview, image upload, create / list / get / edit / cancel / delete, recipients.
  3. the send pipeline (`run_broadcast`) and the scheduler (`tick`, `scheduler_loop`, `start_scheduler`).
  4. app side (`app_*`): inbox, unread count, mark read, mark all read.

Sending: the audience is resolved WHEN IT IS SENT, never at creation. A due broadcast is claimed with one atomic
`UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING`, so several ECS tasks never send it twice. The recipients
are inserted (`ON CONFLICT DO NOTHING`) and the push goes out in pages of 200 with bounded concurrency; a user without any push token
is `no_device`, one with at least one accepted token `sent`, otherwise `failed`. Between pages the broadcast is re-read: a deleted one
stops. A `sending` row whose `updated_at` (a heartbeat written after every page) is older than 10 minutes is resumed after a crash
(only recipients with `push_status IS NULL`). Scheduled rows more than BROADCAST_MAX_LATE_HOURS (default 6) late become `missed`.
"""
import asyncio
import json
import logging
import os
import re
import sys
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from psycopg2.extras import Json, RealDictCursor

from core_functions.db_function import get_db_connection, return_connection
from services import push_service
from utils.timezone import IST, get_utc_now, ist_today
from utils.uploads import IMAGES, read_upload, sniff_type

logger = logging.getLogger(__name__)

# ═══════════════════ constants ═══════════════════
TITLE_MAX = 100
BODY_MAX = 1000
LINK_URL_MAX = 500
LINK_LABEL_MAX = 60
IMAGE_MAX_MB = 5
PUSH_BODY_MAX = 180
PAGE_SIZE = 200                      # recipients pushed per page
PUSH_CONCURRENCY = 10                # users pushed at the same time inside a page
MAX_PARALLEL_BROADCASTS = 3          # broadcasts one process sends at the same time
STALE_SENDING_MINUTES = 10           # a `sending` row not touched for this long is resumed
MIN_LEAD_MINUTES = 1                 # scheduled_at must be at least this far in the future
MAX_LEAD_DAYS = 366
DEFAULT_MAX_LATE_HOURS = 6.0
DEFAULT_INTERVAL_SECONDS = 30.0
NONE_KEY = "__none__"                # "state / district / pincode not provided"
ALL_KEY = "ALL"

AUDIENCE_ROLES = ("admins", "admins_managers", "everyone")
ROLE_IDS = {"admins": (1,), "admins_managers": (1, 2), "everyone": (1, 2, 3)}
STATUSES = ("scheduled", "sending", "sent", "missed", "cancelled")
LIST_STATUSES = ("all",) + STATUSES
RECIPIENT_STATES = ("all", "read", "unread", "failed", "no_device")
VISIBLE_STATUSES = ("sending", "sent")           # statuses a customer can see in the app
ORG_STATUSES = ("active", "inactive", "all")
YES_NO = ("any", "yes", "no")
REFERRAL_VALUES = ("any", "referred", "not_referred")
PLAN_STATES = ("trial_active", "trial_expired", "paid_active", "paid_expired", "no_plan")
PLATFORMS = ("android", "ios")
IMAGE_EXT = {"png": "png", "jpeg": "jpg", "webp": "webp", "gif": "gif"}
IMAGE_CONTENT_TYPE = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
IMAGE_KEY_RE = re.compile(r"^broadcast_images/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(png|jpg|jpeg|webp|gif)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MSG_BUSY = "This message is being sent right now. Try again in a minute."
MSG_NOT_FOUND = "Broadcast not found"
MSG_NO_RECIPIENTS = "No one matches this audience"

_UNDEFINED_TABLE = "42P01"
_tables_missing_logged = False


# ═══════════════════ configuration (environment) ═══════════════════
def max_late_hours() -> float:
    """BROADCAST_MAX_LATE_HOURS: how late a scheduled broadcast may still be sent (default 6); older ones become `missed`."""
    raw = (os.getenv("BROADCAST_MAX_LATE_HOURS") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_MAX_LATE_HOURS
    except ValueError:
        return DEFAULT_MAX_LATE_HOURS
    return value if value > 0 else DEFAULT_MAX_LATE_HOURS


def scheduler_interval() -> float:
    """BROADCAST_SCHEDULER_INTERVAL: seconds between two due checks (default 30)."""
    raw = (os.getenv("BROADCAST_SCHEDULER_INTERVAL") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_INTERVAL_SECONDS
    except ValueError:
        return DEFAULT_INTERVAL_SECONDS
    return value if value >= 1 else DEFAULT_INTERVAL_SECONDS


def scheduler_enabled() -> bool:
    """BROADCAST_SCHEDULER=0 (or false / off / no) switches the background scheduler off; default on."""
    return (os.getenv("BROADCAST_SCHEDULER") or "1").strip().lower() not in ("0", "false", "off", "no")


# ═══════════════════ request models ═══════════════════
class AudiencePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    audience_role: Optional[str] = "admins"
    filters: Optional[Dict[str, Any]] = None


class BroadcastCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str
    body: str
    image_key: Optional[str] = None
    link_url: Optional[str] = None
    link_label: Optional[str] = None
    audience_role: Optional[str] = "admins"
    filters: Optional[Dict[str, Any]] = None
    send_mode: str
    scheduled_at: Optional[str] = None


class BroadcastUpdateRequest(BaseModel):
    """Only the fields that are present are changed (`image_key: null` removes the picture)."""
    model_config = ConfigDict(extra="ignore")
    title: Optional[str] = None
    body: Optional[str] = None
    image_key: Optional[str] = None
    link_url: Optional[str] = None
    link_label: Optional[str] = None
    audience_role: Optional[str] = None
    filters: Optional[Dict[str, Any]] = None
    send_mode: Optional[str] = None
    scheduled_at: Optional[str] = None
    resend: Optional[bool] = None


class AppReadRequest(BaseModel):
    user_id: str
    org_id: str
    broadcast_id: str


class AppReadAllRequest(BaseModel):
    user_id: str
    org_id: str


# ═══════════════════ 1. pure functions ═══════════════════
def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


class FilterError(ValueError):
    """An invalid audience filter (the API answers 400 with the message)."""


def _enum(raw, allowed: Tuple[str, ...], default: str, name: str) -> str:
    if raw is None or raw == "":
        return default
    value = str(raw).strip().lower() if isinstance(raw, str) else raw
    if value not in allowed:
        raise FilterError(f"{name} must be one of: {', '.join(allowed)}")
    return value


def _opt_int(raw, name: str, lo: int, hi: int) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise FilterError(f"{name} must be a whole number")
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if isinstance(raw, str) and re.fullmatch(r"\d{1,9}", raw.strip()):
        raw = int(raw.strip())
    if not isinstance(raw, int):
        raise FilterError(f"{name} must be a whole number")
    if raw < lo or raw > hi:
        raise FilterError(f"{name} must be between {lo} and {hi}")
    return raw


def _opt_date(raw, name: str) -> Optional[str]:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not DATE_RE.match(raw.strip()):
        raise FilterError(f"{name} must be a date like 2026-12-31")
    try:
        date.fromisoformat(raw.strip())
    except ValueError:
        raise FilterError(f"{name} is not a valid date")
    return raw.strip()


def _list(raw, name: str, *, max_items: int = 500) -> Optional[List[Any]]:
    """None when there is no constraint (missing / null / [] / contains ALL); else the de-duplicated list."""
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise FilterError(f"{name} must be a list")
    if len(raw) > max_items:
        raise FilterError(f"{name} has too many entries (max {max_items})")
    if any(isinstance(v, str) and v.strip().upper() == ALL_KEY for v in raw):
        return None
    return list(raw) or None


def _str_values(raw, name: str, *, lower: bool, max_len: int = 200, max_items: int = 500) -> Optional[List[str]]:
    values = _list(raw, name, max_items=max_items)
    if values is None:
        return None
    out: List[str] = []
    for v in values:
        if not isinstance(v, str):
            raise FilterError(f"{name} must contain text values")
        v = v.strip()
        if lower:
            v = v.lower()
        if not v:
            continue
        if len(v) > max_len or "\x00" in v:
            raise FilterError(f"{name} has an invalid value")
        if v not in out:
            out.append(v)
    return out or None


def normalise_filters(raw: Any) -> Dict[str, Any]:
    """The canonical filters object: only the keys that constrain the audience (plus `org_status`, always present), values validated,
    lists de-duplicated, `ALL` / empty lists dropped. Unknown keys are ignored. Raises FilterError. Idempotent."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise FilterError("filters must be an object")
    out: Dict[str, Any] = {"org_status": _enum(raw.get("org_status"), ORG_STATUSES, "active", "org_status")}
    for key in ("states", "districts", "pincodes"):
        values = _str_values(raw.get(key), key, lower=True)
        if values:
            out[key] = values
    states = _list(raw.get("plan_states"), "plan_states", max_items=20)
    if states:
        cleaned = []
        for v in states:
            v = v.strip().lower() if isinstance(v, str) else v
            if v not in PLAN_STATES:
                raise FilterError("plan_states must be a list of: " + ", ".join(PLAN_STATES))
            if v not in cleaned:
                cleaned.append(v)
        out["plan_states"] = cleaned
    ids = _list(raw.get("plan_ids"), "plan_ids", max_items=200)
    if ids:
        cleaned_ids: List[int] = []
        for v in ids:
            n = _opt_int(v, "plan_ids", 0, 2_000_000_000)
            if n is None:
                raise FilterError("plan_ids must be a list of whole numbers")
            if n not in cleaned_ids:
                cleaned_ids.append(n)
        out["plan_ids"] = cleaned_ids
    for key, lo in (("ends_within_days", 0), ("expired_within_days", 1), ("registered_within_days", 1),
                    ("active_within_days", 1), ("inactive_for_days", 1)):
        n = _opt_int(raw.get(key), key, lo, 3650)
        if n is not None:
            out[key] = n
    start, end = _opt_date(raw.get("registered_from"), "registered_from"), _opt_date(raw.get("registered_to"), "registered_to")
    if start and end and start > end:
        raise FilterError("registered_from must not be after registered_to")
    if start:
        out["registered_from"] = start
    if end:
        out["registered_to"] = end
    smin, smax = _opt_int(raw.get("staff_min"), "staff_min", 0, 1_000_000), _opt_int(raw.get("staff_max"), "staff_max", 0, 1_000_000)
    if smin is not None and smax is not None and smin > smax:
        raise FilterError("staff_min must not be above staff_max")
    if smin is not None:
        out["staff_min"] = smin
    if smax is not None:
        out["staff_max"] = smax
    bmin = _opt_int(raw.get("branches_min"), "branches_min", 0, 1_000_000)
    if bmin is not None:
        out["branches_min"] = bmin
    for key in ("business_categories", "install_sources"):
        values = _str_values(raw.get(key), key, lower=True)
        if values:
            out[key] = values
    versions = _str_values(raw.get("app_versions"), "app_versions", lower=False, max_len=40)
    if versions:
        out["app_versions"] = versions
    for key in ("has_gst", "has_paid", "field_staff"):
        value = _enum(raw.get(key), YES_NO, "any", key)
        if value != "any":
            out[key] = value
    referral = _enum(raw.get("referral"), REFERRAL_VALUES, "any", "referral")
    if referral != "any":
        out["referral"] = referral
    platforms = _str_values(raw.get("platforms"), "platforms", lower=True, max_len=10)
    if platforms:
        if any(p not in PLATFORMS for p in platforms):
            raise FilterError("platforms must be a list of: " + ", ".join(PLATFORMS))
        out["platforms"] = platforms
    only = raw.get("only_with_device")
    if only is not None and not isinstance(only, bool):
        raise FilterError("only_with_device must be true or false")
    if only:
        out["only_with_device"] = True
    for key in ("include_org_ids", "exclude_org_ids"):
        values = _str_values(raw.get(key), key, lower=False, max_len=36, max_items=5000)
        if values:
            out[key] = values
    return out


def clean_audience_role(raw: Any) -> str:
    value = (raw.strip().lower() if isinstance(raw, str) else raw) or "admins"
    if value not in AUDIENCE_ROLES:
        raise _bad("audience_role must be one of: " + ", ".join(AUDIENCE_ROLES))
    return value


def clean_audience(audience_role: Any, filters: Any) -> Tuple[str, Dict[str, Any]]:
    """(audience_role, canonical filters) or HTTP 400."""
    role = clean_audience_role(audience_role)
    try:
        return role, normalise_filters(filters)
    except FilterError as exc:
        raise _bad(str(exc))


# ----- audience SQL ---------------------------------------------------------------------------------------------------------------
# Keys of state / district / pincode: lower case, spaces and punctuation removed ("Tamil Nadu" and "Tamilnadu" -> tamilnadu).
# A district key is `<state_key>|<district_key>` (the same district name exists in several states); a pincode key is the 6 digits.
_STRIP = "'[[:space:][:punct:]]+'"
STATE_KEY = f"regexp_replace(lower(COALESCE(o.state, '')), {_STRIP}, '', 'g')"
DISTRICT_KEY = f"regexp_replace(lower(COALESCE(o.district, '')), {_STRIP}, '', 'g')"
DISTRICT_FULL_KEY = f"({STATE_KEY} || '|' || {DISTRICT_KEY})"
PINCODE_KEY = "COALESCE(NULLIF(o.pincode, 0)::bigint::text, '')"
CREATED_IST_DATE = "(o.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Kolkata')::date"
_DEVICE_ROWS = "EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id)"
HAS_DEVICE = f"({_DEVICE_ROWS} OR r.legacy_token)"
AUDIENCE_MODES = ("recipients", "count", "sample")


def _geo_condition(expr: str, none_expr: str, values: List[str]) -> Tuple[str, list]:
    """`expr = ANY(values)` OR (`__none__` listed) `none_expr = ''`; the values are always parameters."""
    real = [v for v in values if v != NONE_KEY]
    parts, params = [], []
    if real:
        parts.append(f"{expr} = ANY(%s)")
        params.append(real)
    if NONE_KEY in values:
        parts.append(f"{none_expr} = ''")
    return "(" + " OR ".join(parts) + ")", params


def build_audience_query(audience_role: str, filters: Any, today: date, mode: str = "recipients") -> Tuple[str, list]:
    """(sql, params) selecting the audience: the eligible users of the organisations that match the filters.

    `today` is the IST date (utils.timezone.ist_today()); every value coming from the filters is a parameter (`%s`), the SQL text only
    ever contains constants. mode: "recipients" -> rows (user_id, org_id, role_id, org_name); "count" -> one row with organizations,
    recipients, with_device, without_device, role_1..3, android, ios; "sample" -> up to 5 distinct organisation names."""
    if mode not in AUDIENCE_MODES:
        raise ValueError("unknown audience mode")
    role = clean_audience_role(audience_role)
    f = normalise_filters(filters)
    roles = ROLE_IDS[role]

    joins: List[Tuple[str, list]] = []              # (sql, params) of the org CTE FROM clause, in order
    org_where: List[Tuple[str, list]] = []          # (sql, params) of the org CTE WHERE clause, in order
    rec_where: List[Tuple[str, list]] = []          # (sql, params) of the final WHERE clause, in order

    plan_keys = ("plan_states", "plan_ids", "ends_within_days", "expired_within_days")
    needs_sub = any(k in f for k in plan_keys)
    needs_trial = any(k in f for k in ("plan_states", "ends_within_days", "expired_within_days"))
    if needs_sub:
        joins.append(("LEFT JOIN LATERAL (SELECT s.id, s.plan_id, s.status, s.end_date FROM subscription s WHERE s.org_id = o.org_id "
                      "ORDER BY s.created_at DESC, s.id DESC LIMIT 1) sub ON true", []))
        joins.append(("CROSS JOIN LATERAL (SELECT COALESCE(sub.status = 'ACTIVE' AND sub.end_date >= %s, false) AS paid_active) pa",
                      [today]))
    if needs_trial:
        joins.append(("LEFT JOIN free_trial ft ON ft.org_id = o.org_id", []))
    if "staff_min" in f or "staff_max" in f:
        joins.append(("LEFT JOIN LATERAL (SELECT COUNT(*) AS n FROM users s WHERE s.parent_id = o.org_id AND s.role_id IN (2, 3) "
                      "AND s.status = 1) sc ON true", []))
    if "branches_min" in f:
        joins.append(("LEFT JOIN LATERAL (SELECT COUNT(*) AS n FROM branch_info b WHERE b.org_id = o.org_id) bc ON true", []))

    org_where.append(("o.org_id IS NOT NULL", []))
    if f["org_status"] == "active":
        org_where.append(("COALESCE(o.status, 1) = 1", []))
    elif f["org_status"] == "inactive":
        org_where.append(("COALESCE(o.status, 1) NOT IN (1, 2)", []))   # 0 only: a soft-deleted organisation (2) is never messaged
    if "states" in f:
        org_where.append(_geo_condition(STATE_KEY, STATE_KEY, f["states"]))
    if "districts" in f:
        org_where.append(_geo_condition(DISTRICT_FULL_KEY, DISTRICT_KEY, f["districts"]))
    if "pincodes" in f:
        org_where.append(_geo_condition(PINCODE_KEY, PINCODE_KEY, f["pincodes"]))
    if "plan_states" in f:
        parts, params = [], []
        for state in f["plan_states"]:
            if state == "paid_active":
                parts.append("pa.paid_active")
            elif state == "paid_expired":
                parts.append("(sub.id IS NOT NULL AND NOT pa.paid_active)")
            elif state == "trial_active":
                parts.append("(NOT pa.paid_active AND COALESCE(ft.end_date >= %s, false))")
                params.append(today)
            elif state == "trial_expired":
                parts.append("(NOT pa.paid_active AND COALESCE(ft.end_date < %s, false))")
                params.append(today)
            elif state == "no_plan":
                parts.append("(sub.id IS NULL AND ft.id IS NULL)")
        org_where.append(("(" + " OR ".join(parts) + ")", params))
    if "plan_ids" in f:
        org_where.append(("sub.plan_id = ANY(%s)", [f["plan_ids"]]))
    if "ends_within_days" in f:
        last = today + timedelta(days=f["ends_within_days"])
        org_where.append(("((pa.paid_active AND sub.end_date <= %s) OR "
                          "(NOT pa.paid_active AND ft.end_date >= %s AND ft.end_date <= %s))", [last, today, last]))
    if "expired_within_days" in f:
        first = today - timedelta(days=f["expired_within_days"])
        org_where.append(("((sub.id IS NOT NULL AND NOT pa.paid_active AND sub.end_date >= %s AND sub.end_date < %s) OR "
                          "(NOT pa.paid_active AND ft.end_date >= %s AND ft.end_date < %s))", [first, today, first, today]))
    if "registered_from" in f:
        org_where.append((f"{CREATED_IST_DATE} >= %s", [date.fromisoformat(f["registered_from"])]))
    if "registered_to" in f:
        org_where.append((f"{CREATED_IST_DATE} <= %s", [date.fromisoformat(f["registered_to"])]))
    if "registered_within_days" in f:
        org_where.append((f"{CREATED_IST_DATE} >= %s", [today - timedelta(days=f["registered_within_days"])]))
    if "staff_min" in f:
        org_where.append(("COALESCE(sc.n, 0) >= %s", [f["staff_min"]]))
    if "staff_max" in f:
        org_where.append(("COALESCE(sc.n, 0) <= %s", [f["staff_max"]]))
    if "branches_min" in f:
        org_where.append(("COALESCE(bc.n, 0) >= %s", [f["branches_min"]]))
    if "business_categories" in f:
        org_where.append(("EXISTS (SELECT 1 FROM company_additional_info c WHERE c.org_id = o.org_id "
                          "AND lower(btrim(c.business_category)) = ANY(%s))", [f["business_categories"]]))
    if "install_sources" in f:
        org_where.append(("EXISTS (SELECT 1 FROM users a WHERE a.org_id = o.org_id AND a.role_id = 1 "
                          "AND lower(btrim(a.install_source)) = ANY(%s))", [f["install_sources"]]))
    if f.get("has_gst") == "yes":
        org_where.append(("COALESCE(btrim(o.org_gst), '') <> ''", []))
    elif f.get("has_gst") == "no":
        org_where.append(("COALESCE(btrim(o.org_gst), '') = ''", []))
    paid = "EXISTS (SELECT 1 FROM gen_payments p WHERE p.org_id = o.org_id AND p.status = 'PAID')"
    if f.get("has_paid") == "yes":
        org_where.append((paid, []))
    elif f.get("has_paid") == "no":
        org_where.append(("NOT " + paid, []))
    if "active_within_days" in f:
        since = datetime.combine(today - timedelta(days=f["active_within_days"]), datetime.min.time(), tzinfo=IST)
        org_where.append(("EXISTS (SELECT 1 FROM app_event e WHERE e.org_id = o.org_id AND e.event_time >= %s)", [since]))
    if "inactive_for_days" in f:
        since = datetime.combine(today - timedelta(days=f["inactive_for_days"]), datetime.min.time(), tzinfo=IST)
        org_where.append(("NOT EXISTS (SELECT 1 FROM app_event e WHERE e.org_id = o.org_id AND e.event_time >= %s)", [since]))
    referred = "EXISTS (SELECT 1 FROM referral x WHERE x.referred_org_id = o.org_id)"
    if f.get("referral") == "referred":
        org_where.append((referred, []))
    elif f.get("referral") == "not_referred":
        org_where.append(("NOT " + referred, []))
    if "include_org_ids" in f:
        org_where.append(("o.org_id = ANY(%s)", [f["include_org_ids"]]))
    if "exclude_org_ids" in f:
        org_where.append(("NOT (o.org_id = ANY(%s))", [f["exclude_org_ids"]]))

    # recipients: the owner admin (users.org_id) and the managers / staff (users.parent_id) of each matching organisation
    rec_cols = ("u.user_id, u.role_id, u.is_field_staff, COALESCE(u.status, 1) AS user_status, "
                "(COALESCE(u.push_token, '') <> '') AS legacy_token, g.org_id, g.org_name, g.org_status")
    rec_parts = [f"SELECT {rec_cols} FROM org g JOIN users u ON u.org_id = g.org_id AND u.role_id = 1"]
    rec_params: list = []
    staff_roles = [r for r in roles if r != 1]
    if staff_roles:
        rec_parts.append(f"SELECT {rec_cols} FROM org g JOIN users u ON u.parent_id = g.org_id AND u.role_id = ANY(%s)")
        rec_params.append(staff_roles)

    rec_where.append(("(r.user_status = 1 OR (r.org_status NOT IN (1, 2) AND r.user_status = 0))", []))
    if "platforms" in f:
        rec_where.append(("EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id AND lower(t.platform) = ANY(%s))",
                          [f["platforms"]]))
    if f.get("only_with_device"):
        rec_where.append((HAS_DEVICE, []))
    if "app_versions" in f:
        rec_where.append(("(SELECT e.app_version FROM app_event e WHERE e.user_id = r.user_id AND e.app_version IS NOT NULL "
                          "ORDER BY e.event_time DESC LIMIT 1) = ANY(%s)", [f["app_versions"]]))
    if f.get("field_staff") == "yes":
        rec_where.append(("(r.role_id <> 3 OR r.is_field_staff = 1)", []))
    elif f.get("field_staff") == "no":
        rec_where.append(("(r.role_id <> 3 OR COALESCE(r.is_field_staff, 0) = 0)", []))

    params: list = []
    for _sql, p in joins:
        params += p
    for _sql, p in org_where:
        params += p
    params += rec_params
    for _sql, p in rec_where:
        params += p

    org_cte = ("SELECT o.org_id, o.org_name, COALESCE(o.status, 1) AS org_status FROM org_info o "
               + " ".join(j for j, _ in joins) + " WHERE " + " AND ".join(w for w, _ in org_where))
    rec_cte = " UNION ALL ".join(rec_parts)
    final_where = " AND ".join(w for w, _ in rec_where)
    head = f"WITH org AS ({org_cte}), rec AS ({rec_cte}) "
    if mode == "recipients":
        tail = f"SELECT r.user_id, r.org_id, r.role_id, r.org_name FROM rec r WHERE {final_where}"
    elif mode == "sample":
        tail = f"SELECT DISTINCT r.org_name FROM rec r WHERE {final_where} ORDER BY r.org_name LIMIT 5"
    else:
        tail = (
            "SELECT COUNT(DISTINCT r.org_id) AS organizations, COUNT(*) AS recipients, "
            "COUNT(*) FILTER (WHERE d.has_device) AS with_device, COUNT(*) FILTER (WHERE NOT d.has_device) AS without_device, "
            "COUNT(*) FILTER (WHERE r.role_id = 1) AS role_1, COUNT(*) FILTER (WHERE r.role_id = 2) AS role_2, "
            "COUNT(*) FILTER (WHERE r.role_id = 3) AS role_3, "
            "COUNT(*) FILTER (WHERE d.has_android) AS android, COUNT(*) FILTER (WHERE d.has_ios) AS ios "
            "FROM rec r CROSS JOIN LATERAL (SELECT " + HAS_DEVICE + " AS has_device, "
            "EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id AND lower(t.platform) = 'android') AS has_android, "
            "EXISTS (SELECT 1 FROM user_push_tokens t WHERE t.user_id = r.user_id AND lower(t.platform) = 'ios') AS has_ios) d "
            f"WHERE {final_where}")
    return head + tail, params


# ----- content validation ----------------------------------------------------------------------------------------------------------
def _text(raw: Any, name: str, max_len: int, *, required: bool) -> Optional[str]:
    if raw is None:
        if required:
            raise _bad(f"{name} is required")
        return None
    if not isinstance(raw, str):
        raise _bad(f"{name} must be text")
    value = raw.replace("\x00", "").strip()
    if not value:
        if required:
            raise _bad(f"{name} is required")
        return None
    if len(value) > max_len:
        raise _bad(f"{name} is too long (max {max_len} characters)")
    return value


def clean_title(raw: Any) -> str:
    return _text(raw, "title", TITLE_MAX, required=True)


def clean_body(raw: Any) -> str:
    return _text(raw, "body", BODY_MAX, required=True)


def clean_link_label(raw: Any) -> Optional[str]:
    return _text(raw, "link_label", LINK_LABEL_MAX, required=False)


def clean_link_url(raw: Any) -> Optional[str]:
    """None for empty; else an https link (max 500 characters, a host, no spaces or control characters)."""
    value = _text(raw, "link_url", LINK_URL_MAX, required=False)
    if value is None:
        return None
    if re.search(r"[\s\x00-\x1f\x7f]", value) or not value.lower().startswith("https://"):
        raise _bad("link_url must be an https:// link")
    try:
        parsed = urlparse(value)
        host = parsed.hostname
    except ValueError:
        raise _bad("link_url is not a valid link")
    if not host or "." not in host:
        raise _bad("link_url is not a valid link")
    return value


def clean_image_key(raw: Any) -> Optional[str]:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not IMAGE_KEY_RE.match(raw.strip()):
        raise _bad("image_key is not a key returned by the image upload")
    return raw.strip()


def parse_scheduled_at(raw: Any) -> datetime:
    """ISO-8601 -> aware UTC datetime. A value without an offset is Indian time (IST)."""
    if not isinstance(raw, str) or not raw.strip():
        raise _bad("scheduled_at is required to schedule")
    text = raw.strip()
    try:
        value = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    except ValueError:
        raise _bad("scheduled_at must be an ISO-8601 date and time, e.g. 2026-12-31T10:00:00+05:30")
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(timezone.utc)


def check_schedule_time(value: datetime, now: datetime) -> datetime:
    if value < now + timedelta(minutes=MIN_LEAD_MINUTES):
        raise _bad(f"scheduled_at must be at least {MIN_LEAD_MINUTES} minute in the future")
    if value > now + timedelta(days=MAX_LEAD_DAYS):
        raise _bad(f"scheduled_at must be within {MAX_LEAD_DAYS} days")
    return value


def push_status_for(token_count: int, accepted: int) -> str:
    """The recipient's push status: no token -> no_device; at least one token accepted -> sent; else failed."""
    if token_count <= 0:
        return "no_device"
    return "sent" if accepted > 0 else "failed"


def push_body(body: str) -> str:
    """The first 180 characters of the message for the notification (an ellipsis when cut)."""
    body = (body or "").strip()
    return body if len(body) <= PUSH_BODY_MAX else body[:PUSH_BODY_MAX].rstrip() + "…"


def image_content_type(image_key: Optional[str]) -> Optional[str]:
    if not image_key or "." not in image_key:
        return None
    return IMAGE_CONTENT_TYPE.get(image_key.rsplit(".", 1)[1].lower())


# ----- state machine -----------------------------------------------------------------------------------------------------------------
def plan_create(send_mode: Any, scheduled_at_raw: Any, now: datetime) -> Tuple[datetime, bool]:
    """(scheduled_at, start_now) of a new broadcast. `now`: due immediately, sending starts in the background. `schedule`: a future time."""
    mode = send_mode.strip().lower() if isinstance(send_mode, str) else send_mode
    if mode == "now":
        return now, True
    if mode == "schedule":
        return check_schedule_time(parse_scheduled_at(scheduled_at_raw), now), False
    raise _bad("send_mode must be now or schedule")


@dataclass
class UpdatePlan:
    fields: Dict[str, Any] = field(default_factory=dict)   # column -> new value (updated_at / updated_by are added by the writer)
    start: Optional[str] = None                             # None | "send_now" (claim and send) | "resend" (status already sending)
    check_audience: bool = False                            # the resulting audience must have at least one recipient
    reset_recipients: bool = False                          # re-send round: read_at / push_status / pushed_at are cleared
    drop_image_key: Optional[str] = None                    # an S3 object no longer used by this broadcast
    audience: Tuple[str, Dict[str, Any]] = ("admins", {})   # the audience after the change


CONTENT_FIELDS = ("title", "body", "image_key", "link_url", "link_label")
_CLEANERS = {"title": clean_title, "body": clean_body, "image_key": clean_image_key, "link_url": clean_link_url,
             "link_label": clean_link_label}


def plan_update(current: Dict[str, Any], patch: Dict[str, Any], now: datetime) -> UpdatePlan:
    """What a PUT does to `current` (a broadcast row), decided WITHOUT touching the database. `patch` = only the fields the client sent.
    Raises HTTPException 400 (invalid / not allowed) or 409 (sending)."""
    status = current["status"]
    if status == "sending":
        raise HTTPException(status_code=409, detail=MSG_BUSY)
    if status not in STATUSES:
        raise HTTPException(status_code=409, detail="Unexpected status")
    plan = UpdatePlan()

    merged = {f: current.get(f) for f in CONTENT_FIELDS}
    for name in CONTENT_FIELDS:
        if name in patch:
            merged[name] = _CLEANERS[name](patch[name])
    merged["title"], merged["body"] = clean_title(merged["title"]), clean_body(merged["body"])
    if merged["link_url"] is None:
        merged["link_label"] = None
    content_changed = False
    for name in CONTENT_FIELDS:
        if merged[name] != current.get(name):
            plan.fields[name] = merged[name]
            content_changed = True
    if current.get("image_key") and merged["image_key"] != current["image_key"]:
        plan.drop_image_key = current["image_key"]

    cur_role, cur_filters = clean_audience(current.get("audience_role"), current.get("filters"))
    new_role, new_filters = cur_role, cur_filters
    if "audience_role" in patch and patch["audience_role"] is not None:
        new_role = clean_audience_role(patch["audience_role"])
    if "filters" in patch and patch["filters"] is not None:
        new_role, new_filters = clean_audience(new_role, patch["filters"])
    audience_changed = (new_role, new_filters) != (cur_role, cur_filters)
    plan.audience = (new_role, new_filters)
    mode = patch.get("send_mode")
    mode = mode.strip().lower() if isinstance(mode, str) else mode

    if status == "sent":
        if audience_changed:
            raise _bad("The audience of a message that was already sent cannot be changed")
        if mode == "schedule":
            raise _bad("A message that was already sent cannot be scheduled again")
        if mode not in (None, "now"):
            raise _bad("send_mode must be now or schedule")
        if content_changed or patch.get("resend") is True:
            plan.start = "resend"
            plan.reset_recipients = True
            plan.fields.update({"status": "sending", "send_started_at": now, "push_sent": 0, "push_failed": 0, "no_device": 0})
        return plan

    # scheduled | missed | cancelled: every field may change, and the message can be (re)scheduled or sent now
    if new_role != cur_role:
        plan.fields["audience_role"] = new_role
    if new_filters != cur_filters:
        plan.fields["filters"] = new_filters
    if mode is None and patch.get("scheduled_at") is not None:
        if status != "scheduled":
            raise _bad("send_mode is required to schedule this message again")
        mode = "schedule"
    if mode == "now":
        plan.fields.update({"status": "scheduled", "scheduled_at": now})
        plan.start = "send_now"
        plan.check_audience = True
    elif mode == "schedule":
        raw = patch.get("scheduled_at")
        if raw is None:
            existing = current.get("scheduled_at")
            if status == "scheduled" and existing is not None and existing >= now + timedelta(minutes=MIN_LEAD_MINUTES):
                value = existing
            else:
                raise _bad("scheduled_at is required to schedule")
        else:
            value = check_schedule_time(parse_scheduled_at(raw), now)
        plan.fields.update({"status": "scheduled", "scheduled_at": value})
        plan.check_audience = True
    elif mode is not None:
        raise _bad("send_mode must be now or schedule")
    elif audience_changed and status == "scheduled":
        plan.check_audience = True
    return plan


# ═══════════════════ database helpers ═══════════════════
def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return str(value)


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _now() -> datetime:
    return get_utc_now()


def _today() -> date:
    return ist_today()


def _tables_missing(exc: Exception) -> bool:
    return getattr(exc, "pgcode", None) == _UNDEFINED_TABLE


def _log_tables_missing(what: str) -> None:
    global _tables_missing_logged
    if not _tables_missing_logged:
        _tables_missing_logged = True
        logger.error("broadcast: the tables broadcast / broadcast_recipient do not exist in this schema (first seen in %s). "
                     "Apply migrations/043_broadcasts.sql.", what)


def _unexpected(what: str, exc: Exception) -> HTTPException:
    if _tables_missing(exc):
        _log_tables_missing(what)
        return HTTPException(status_code=503, detail="Broadcasts are not set up yet")
    logger.exception("broadcast: %s failed", what)
    return HTTPException(status_code=500, detail="Internal server error")


_UNSET = object()


def _run(what: str, fn: Callable, *, http: bool = True, if_missing: Any = _UNSET):
    """Run `fn(conn)` on a pooled connection in the CALLING thread: commit on success, roll back on any error. With http=True errors
    other than HTTPException become 500 / 503 (tables missing); with http=False they propagate (the scheduler logs them).
    `if_missing`: what the app-side READ routes answer while the tables do not exist yet (instead of a constant stream of 5xx)."""
    conn = get_db_connection()
    try:
        out = fn(conn)
        conn.commit()
        return out
    except HTTPException:
        _rollback(conn)
        raise
    except Exception as exc:
        _rollback(conn)
        if if_missing is not _UNSET and _tables_missing(exc):
            _log_tables_missing(what)
            return if_missing
        if http:
            raise _unexpected(what, exc)
        raise
    finally:
        return_connection(conn)


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _cursor(conn):
    return conn.cursor(cursor_factory=RealDictCursor)


# ----- S3 (thin, replaced by the tests) ----------------------------------------------------------------------------------------------
def _s3_put(key: str, data: bytes, content_type: str) -> None:
    from ml import s3
    s3.s3.put_object(Bucket=s3.S3_BUCKET, Key=key, Body=data, ContentType=content_type)


def _s3_presign(key: Optional[str]) -> Optional[str]:
    if not key:
        return None
    from ml.s3 import get_chat_file_presigned_url
    return get_chat_file_presigned_url(key)


def _s3_delete(key: str) -> None:
    from ml.s3 import delete_s3_object
    delete_s3_object(key)


def _delete_image_quietly(key: Optional[str], *, keep_for: Optional[str] = None) -> None:
    """Best-effort removal of a picture nobody uses any more (the row is already updated, so a storage problem only leaves an orphan
    object and must never fail the request). Skipped while another live broadcast still points at the same key."""
    if not key:
        return
    try:
        def check(conn):
            with _cursor(conn) as cur:
                cur.execute("SELECT 1 FROM broadcast WHERE image_key = %s AND deleted_at IS NULL AND broadcast_id IS DISTINCT FROM %s LIMIT 1",
                            (key, keep_for))
                return cur.fetchone() is not None
        if _run("image reference check", check, http=False):
            return
        _s3_delete(key)
    except Exception as exc:
        logger.warning("broadcast: could not delete the picture %s from storage: %s", key, exc)


# ═══════════════════ the broadcast object ═══════════════════
_OBJECT_SELECT = """
    SELECT b.*, COALESCE(rc.total, 0) AS rows_total, COALESCE(rc.read_rows, 0) AS read_count
    FROM broadcast b
    LEFT JOIN LATERAL (SELECT COUNT(*) AS total, COUNT(r.read_at) AS read_rows
                       FROM broadcast_recipient r WHERE r.broadcast_id = b.broadcast_id) rc ON true
"""


def broadcast_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    """The wire object of section 3.1 of the contract (all timestamps ISO-8601 UTC with Z)."""
    read_count = int(row.get("read_count") or 0)
    total = int(row.get("rows_total") or 0)
    filters = row.get("filters")
    if isinstance(filters, str):
        filters = json.loads(filters)
    return {
        "broadcast_id": row["broadcast_id"], "title": row["title"], "body": row["body"],
        "image_url": _s3_presign(row.get("image_key")), "image_key": row.get("image_key"),
        "link_url": row.get("link_url"), "link_label": row.get("link_label"),
        "audience_role": row["audience_role"], "filters": filters or {},
        "status": row["status"], "scheduled_at": _iso(row.get("scheduled_at")), "last_sent_at": _iso(row.get("last_sent_at")),
        "send_count": int(row.get("send_count") or 0), "recipient_count": int(row.get("recipient_count") or 0),
        "read_count": read_count, "unread_count": max(total - read_count, 0),
        "push_sent": int(row.get("push_sent") or 0), "push_failed": int(row.get("push_failed") or 0),
        "no_device": int(row.get("no_device") or 0),
        "created_by": row.get("created_by"), "created_at": _iso(row.get("created_at")), "updated_at": _iso(row.get("updated_at")),
    }


def _fetch_object(cur, broadcast_id: str) -> Dict[str, Any]:
    cur.execute(_OBJECT_SELECT + " WHERE b.broadcast_id = %s AND b.deleted_at IS NULL", (broadcast_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)
    return row


# ═══════════════════ 2. operator side ═══════════════════
def _merge_variants(rows: Iterable[Tuple[str, str, int]]) -> List[Dict[str, Any]]:
    """[(key, original spelling, organisations)] -> [{"key","label","count"}]: spellings of one key are merged, the label is the most
    frequent spelling (ties: the alphabetically first), sorted by label."""
    counts: Dict[str, int] = {}
    spellings: Dict[str, Counter] = {}
    for key, label, n in rows:
        if not key:
            continue
        counts[key] = counts.get(key, 0) + int(n)
        spellings.setdefault(key, Counter())[label] += int(n)
    out = []
    for key, total in counts.items():
        label = sorted(spellings[key].items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        out.append({"key": key, "label": label, "count": total})
    out.sort(key=lambda d: (d["label"].lower(), d["key"]))
    return out


def merge_geo_rows(rows: Iterable[Tuple[str, str, str, str, str, int]]) -> Dict[str, List[Dict[str, Any]]]:
    """[(state_key, state spelling, district_key, district spelling, pincode, organisations)] -> states / districts / pincodes options.
    A district key is `<state_key>|<district_key>`; a pincode key is the pincode itself (its state / district = the most frequent pair)."""
    rows = [(sk or "", sl or "", dk or "", dl or "", pk or "", int(n)) for sk, sl, dk, dl, pk, n in rows]
    states = _merge_variants((sk, sl, n) for sk, sl, _dk, _dl, _pk, n in rows if sk)
    district_rows = [(f"{sk}|{dk}", dl, n) for sk, _sl, dk, dl, _pk, n in rows if dk]
    districts = _merge_variants(district_rows)
    state_of = {}
    for sk, _sl, dk, _dl, _pk, _n in rows:
        if dk:
            state_of[f"{sk}|{dk}"] = sk
    for d in districts:
        d["state_key"] = state_of[d["key"]]
    pin_pairs: Dict[str, Counter] = {}
    for sk, _sl, dk, _dl, pk, n in rows:
        if pk:
            pin_pairs.setdefault(pk, Counter())[(sk, dk)] += n
    pincodes = _merge_variants((pk, pk, n) for _sk, _sl, _dk, _dl, pk, n in rows if pk)
    for p in pincodes:
        (sk, dk), _ = sorted(pin_pairs[p["key"]].items(), key=lambda kv: (-kv[1], kv[0]))[0]
        p["state_key"], p["district_key"] = sk, dk
    pincodes.sort(key=lambda d: d["key"])
    return {"states": states, "districts": districts, "pincodes": pincodes}


def _version_sort_key(label: str):
    parts = re.split(r"[.\-+]", label)
    return tuple(int(p) if p.isdigit() else -1 for p in parts)


def filter_options_sync(conn) -> Dict[str, Any]:
    with _cursor(conn) as cur:
        cur.execute(f"""
            SELECT {STATE_KEY} AS sk, btrim(COALESCE(o.state, '')) AS sl, {DISTRICT_KEY} AS dk, btrim(COALESCE(o.district, '')) AS dl,
                   {PINCODE_KEY} AS pk, COUNT(*) AS n
            FROM org_info o WHERE o.org_id IS NOT NULL GROUP BY 1, 2, 3, 4, 5
        """)
        geo = merge_geo_rows((r["sk"], r["sl"], r["dk"], r["dl"], r["pk"], r["n"]) for r in cur.fetchall())
        cur.execute("""
            SELECT lower(btrim(c.business_category)) AS k, btrim(c.business_category) AS label, COUNT(DISTINCT c.org_id) AS n
            FROM company_additional_info c
            WHERE c.org_id IS NOT NULL AND COALESCE(btrim(c.business_category), '') <> '' GROUP BY 1, 2
        """)
        categories = _merge_variants((r["k"], r["label"], r["n"]) for r in cur.fetchall())
        cur.execute("""
            SELECT lower(btrim(u.install_source)) AS k, btrim(u.install_source) AS label, COUNT(DISTINCT u.org_id) AS n
            FROM users u JOIN org_info o ON o.org_id = u.org_id
            WHERE u.role_id = 1 AND COALESCE(btrim(u.install_source), '') <> '' GROUP BY 1, 2
        """)
        sources = _merge_variants((r["k"], r["label"], r["n"]) for r in cur.fetchall())
        cur.execute("SELECT plan_id, plan_name, plan_month FROM gen_plans ORDER BY plan_name, plan_month, plan_id")
        plans = [{"plan_id": r["plan_id"],
                  "label": f"{r['plan_name']} - {r['plan_month']} month{'s' if r['plan_month'] != 1 else ''}"}
                 for r in cur.fetchall()]
        # versions people really run: the latest version each user's app reported in the last 90 days
        cur.execute("""
            SELECT x.app_version AS k, COUNT(DISTINCT x.org_id) AS n
            FROM (SELECT DISTINCT ON (e.user_id) e.user_id, e.org_id, e.app_version FROM app_event e
                  WHERE e.event_time >= %s AND e.app_version IS NOT NULL AND e.app_version <> ''
                  ORDER BY e.user_id, e.event_time DESC) x
            GROUP BY 1
        """, (_now() - timedelta(days=90),))
        versions = [{"key": r["k"], "label": r["k"], "count": int(r["n"])} for r in cur.fetchall()]
        versions.sort(key=lambda d: _version_sort_key(d["label"]), reverse=True)
    return {**geo, "business_categories": categories, "plans": plans, "install_sources": sources, "app_versions": versions,
            "platforms": list(PLATFORMS)}


async def op_filter_options() -> Dict[str, Any]:
    return await asyncio.to_thread(_run, "filter options", filter_options_sync)


def preview_sync(conn, audience_role: str, filters: Dict[str, Any]) -> Dict[str, Any]:
    today = _today()
    with _cursor(conn) as cur:
        sql, params = build_audience_query(audience_role, filters, today, "count")
        cur.execute(sql, params)
        row = cur.fetchone() or {}
        sql, params = build_audience_query(audience_role, filters, today, "sample")
        cur.execute(sql, params)
        sample = [r["org_name"] for r in cur.fetchall()]
    n = lambda key: int(row.get(key) or 0)  # noqa: E731
    return {"organizations": n("organizations"), "recipients": n("recipients"), "with_device": n("with_device"),
            "without_device": n("without_device"),
            "by_role": {"1": n("role_1"), "2": n("role_2"), "3": n("role_3")},
            "by_platform": {"android": n("android"), "ios": n("ios")}, "sample_orgs": sample}


async def op_audience_preview(req: AudiencePreviewRequest) -> Dict[str, Any]:
    role, filters = clean_audience(req.audience_role, req.filters)
    return await asyncio.to_thread(_run, "audience preview", lambda conn: preview_sync(conn, role, filters))


async def op_upload_image(upload) -> Dict[str, str]:
    """POST /image: png / jpeg / webp / gif by their first bytes (415 otherwise), 5 MB (413). Stored as broadcast_images/<uuid>.<ext>."""
    data = await read_upload(upload, IMAGE_MAX_MB, IMAGES)
    ext = IMAGE_EXT[sniff_type(data[:16])]
    key = f"broadcast_images/{uuid.uuid4()}.{ext}"
    try:
        await asyncio.to_thread(_s3_put, key, data, IMAGE_CONTENT_TYPE[ext])
    except Exception as exc:
        logger.exception("broadcast: picture upload failed")
        raise HTTPException(status_code=502, detail="The picture could not be stored, try again")
    return {"image_key": key, "image_url": _s3_presign(key)}


def _insert_row(cur, p: Dict[str, Any], operator: Optional[str], now: datetime) -> str:
    broadcast_id = str(uuid.uuid4())
    cur.execute(
        """
        INSERT INTO broadcast (broadcast_id, title, body, image_key, link_url, link_label, audience_role, filters, status,
                               scheduled_at, created_by, updated_by, created_at, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, %s, %s)
        """,
        (broadcast_id, p["title"], p["body"], p["image_key"], p["link_url"], p["link_label"], p["audience_role"],
         Json(p["filters"]), p["scheduled_at"], operator, operator, now, now),
    )
    return broadcast_id


def _count_audience(cur, audience_role: str, filters: Dict[str, Any]) -> int:
    sql, params = build_audience_query(audience_role, filters, _today(), "count")
    cur.execute(sql, params)
    return int((cur.fetchone() or {}).get("recipients") or 0)


def create_sync(conn, p: Dict[str, Any], operator: Optional[str], now: datetime) -> Dict[str, Any]:
    with _cursor(conn) as cur:
        if _count_audience(cur, p["audience_role"], p["filters"]) == 0:
            raise _bad(MSG_NO_RECIPIENTS)
        broadcast_id = _insert_row(cur, p, operator, now)
        return broadcast_payload(_fetch_object(cur, broadcast_id))


async def op_create(req: BroadcastCreateRequest, operator: Optional[str]) -> Dict[str, Any]:
    now = _now()
    role, filters = clean_audience(req.audience_role, req.filters)
    scheduled_at, start_now = plan_create(req.send_mode, req.scheduled_at, now)
    p = {"title": clean_title(req.title), "body": clean_body(req.body), "image_key": clean_image_key(req.image_key),
         "link_url": clean_link_url(req.link_url), "link_label": None, "audience_role": role, "filters": filters,
         "scheduled_at": scheduled_at}
    if p["link_url"]:
        p["link_label"] = clean_link_label(req.link_label)
    out = await asyncio.to_thread(_run, "create", lambda conn: create_sync(conn, p, operator, now))
    if start_now:
        start_background(out["broadcast_id"], claim=True)
    return out


def list_sync(conn, status: str, q: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
    where, params = ["b.deleted_at IS NULL"], []
    if status != "all":
        where.append("b.status = %s")
        params.append(status)
    term = (q or "").strip()
    if term:
        where.append("(b.title ILIKE %s OR b.body ILIKE %s)")
        params += [_like(term), _like(term)]
    clause = " AND ".join(where)
    with _cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM broadcast b WHERE {clause}", params)
        total = int(cur.fetchone()["n"])
        cur.execute(f"{_OBJECT_SELECT} WHERE {clause} ORDER BY b.created_at DESC, b.id DESC LIMIT %s OFFSET %s",
                    params + [limit, offset])
        items = [broadcast_payload(r) for r in cur.fetchall()]
    return {"items": items, "total": total}


async def op_list(status: Optional[str], q: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
    status = (status or "all").strip().lower()
    if status not in LIST_STATUSES:
        raise _bad("status must be one of: " + ", ".join(LIST_STATUSES))
    limit, offset = max(1, min(int(limit or 50), 200)), max(0, int(offset or 0))
    return await asyncio.to_thread(_run, "list", lambda conn: list_sync(conn, status, q, limit, offset))


async def op_get(broadcast_id: str) -> Dict[str, Any]:
    def work(conn):
        with _cursor(conn) as cur:
            return broadcast_payload(_fetch_object(cur, broadcast_id))
    return await asyncio.to_thread(_run, "get", work)


_UPDATABLE = {"title", "body", "image_key", "link_url", "link_label", "audience_role", "filters", "status", "scheduled_at",
              "send_started_at", "push_sent", "push_failed", "no_device"}


def update_sync(conn, broadcast_id: str, patch: Dict[str, Any], operator: Optional[str], now: datetime) -> Tuple[Dict[str, Any], UpdatePlan]:
    with _cursor(conn) as cur:
        cur.execute("SELECT * FROM broadcast WHERE broadcast_id = %s AND deleted_at IS NULL FOR UPDATE", (broadcast_id,))
        current = cur.fetchone()
        if not current:
            raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)
        plan = plan_update(dict(current), patch, now)
        if plan.check_audience:
            role, filters = plan.audience
            if _count_audience(cur, role, filters) == 0:
                raise _bad(MSG_NO_RECIPIENTS)
        if plan.fields:
            assert set(plan.fields) <= _UPDATABLE
            sets, params = [], []
            for column, value in plan.fields.items():
                sets.append(f"{column} = %s")
                params.append(Json(value) if column == "filters" else value)
            cur.execute(f"UPDATE broadcast SET {', '.join(sets)}, updated_by = %s, updated_at = %s "
                        "WHERE broadcast_id = %s AND deleted_at IS NULL AND status = %s",
                        params + [operator, now, broadcast_id, current["status"]])
            if cur.rowcount != 1:
                raise HTTPException(status_code=409, detail=MSG_BUSY)
        if plan.reset_recipients:
            cur.execute("UPDATE broadcast_recipient SET read_at = NULL, push_status = NULL, pushed_at = NULL WHERE broadcast_id = %s",
                        (broadcast_id,))
        return broadcast_payload(_fetch_object(cur, broadcast_id)), plan


async def op_update(broadcast_id: str, req: BroadcastUpdateRequest, operator: Optional[str]) -> Dict[str, Any]:
    patch = req.model_dump(exclude_unset=True)
    now = _now()
    out, plan = await asyncio.to_thread(_run, "edit", lambda conn: update_sync(conn, broadcast_id, patch, operator, now))
    if plan.drop_image_key:
        await asyncio.to_thread(_delete_image_quietly, plan.drop_image_key, keep_for=broadcast_id)
    if plan.start == "send_now":
        start_background(broadcast_id, claim=True)
    elif plan.start == "resend":
        start_background(broadcast_id, claim=False)
    return out


def cancel_sync(conn, broadcast_id: str, operator: Optional[str], now: datetime) -> Dict[str, Any]:
    with _cursor(conn) as cur:
        cur.execute("UPDATE broadcast SET status = 'cancelled', updated_by = %s, updated_at = %s "
                    "WHERE broadcast_id = %s AND status = 'scheduled' AND deleted_at IS NULL RETURNING broadcast_id",
                    (operator, now, broadcast_id))
        if not cur.fetchone():
            cur.execute("SELECT status FROM broadcast WHERE broadcast_id = %s AND deleted_at IS NULL", (broadcast_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)
            raise HTTPException(status_code=409, detail="Only a scheduled message can be cancelled")
        return broadcast_payload(_fetch_object(cur, broadcast_id))


async def op_cancel(broadcast_id: str, operator: Optional[str]) -> Dict[str, Any]:
    return await asyncio.to_thread(_run, "cancel", lambda conn: cancel_sync(conn, broadcast_id, operator, _now()))


def delete_sync(conn, broadcast_id: str, operator: Optional[str], now: datetime) -> Optional[str]:
    with _cursor(conn) as cur:
        cur.execute("UPDATE broadcast SET deleted_at = %s, updated_at = %s, updated_by = %s, "
                    "status = CASE WHEN status = 'scheduled' THEN 'cancelled' ELSE status END "
                    "WHERE broadcast_id = %s AND deleted_at IS NULL RETURNING image_key", (now, now, operator, broadcast_id))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)
        return row["image_key"]


async def op_delete(broadcast_id: str, operator: Optional[str]) -> Dict[str, Any]:
    image_key = await asyncio.to_thread(_run, "delete", lambda conn: delete_sync(conn, broadcast_id, operator, _now()))
    if image_key:
        await asyncio.to_thread(_delete_image_quietly, image_key, keep_for=broadcast_id)
    return {"success": True}


def recipients_sync(conn, broadcast_id: str, state: str, q: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
    where, params = ["r.broadcast_id = %s"], [broadcast_id]
    if state == "read":
        where.append("r.read_at IS NOT NULL")
    elif state == "unread":
        where.append("r.read_at IS NULL")
    elif state in ("failed", "no_device"):
        where.append("r.push_status = %s")
        params.append(state)
    term = (q or "").strip()
    if term:
        like = _like(term)
        where.append("(u.name ILIKE %s OR o.org_name ILIKE %s OR u.mobile_number ILIKE %s OR u.email ILIKE %s)")
        params += [like, like, like, like]
    clause = " AND ".join(where)
    with _cursor(conn) as cur:
        _fetch_object(cur, broadcast_id)                                  # 404 for an unknown / deleted broadcast
        join = "FROM broadcast_recipient r LEFT JOIN users u ON u.user_id = r.user_id LEFT JOIN org_info o ON o.org_id = r.org_id"
        cur.execute(f"SELECT COUNT(*) AS n {join} WHERE {clause}", params)
        total = int(cur.fetchone()["n"])
        cur.execute(
            f"SELECT r.user_id, u.name, r.role_id, r.org_id, o.org_name, u.mobile_number, u.email, r.push_status, r.pushed_at, r.read_at "
            f"{join} WHERE {clause} ORDER BY r.id LIMIT %s OFFSET %s", params + [limit, offset])
        items = [{"user_id": r["user_id"], "name": r["name"], "role_id": r["role_id"], "org_id": r["org_id"],
                  "org_name": r["org_name"], "mobile_number": r["mobile_number"], "email": r["email"],
                  "push_status": r["push_status"], "pushed_at": _iso(r["pushed_at"]), "read_at": _iso(r["read_at"])}
                 for r in cur.fetchall()]
    return {"items": items, "total": total}


async def op_recipients(broadcast_id: str, state: Optional[str], q: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
    state = (state or "all").strip().lower()
    if state not in RECIPIENT_STATES:
        raise _bad("state must be one of: " + ", ".join(RECIPIENT_STATES))
    limit, offset = max(1, min(int(limit or 50), 500)), max(0, int(offset or 0))
    return await asyncio.to_thread(_run, "recipients", lambda conn: recipients_sync(conn, broadcast_id, state, q, limit, offset))


# ═══════════════════ 3. the send pipeline ═══════════════════
_running_ids: set = set()               # broadcasts this process is sending right now
_running_tasks: set = set()             # asyncio tasks (kept referenced until they finish)


def claim_sync(conn, now: datetime, broadcast_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Atomically take ONE broadcast to send: a scheduled one that is due (and not too late), or a `sending` one nobody has touched for
    STALE_SENDING_MINUTES (a crashed task). `FOR UPDATE SKIP LOCKED` keeps several tasks from taking the same row."""
    late_cutoff = now - timedelta(hours=max_late_hours())
    stale_cutoff = now - timedelta(minutes=STALE_SENDING_MINUTES)
    only = "AND broadcast_id = %(bid)s" if broadcast_id else ""
    with _cursor(conn) as cur:
        cur.execute(
            f"""
            UPDATE broadcast
            SET status = 'sending',
                send_started_at = CASE WHEN status = 'scheduled' THEN %(now)s ELSE send_started_at END,
                updated_at = %(now)s
            WHERE id = (
                SELECT id FROM broadcast
                WHERE deleted_at IS NULL {only}
                  AND ((status = 'scheduled' AND scheduled_at <= %(now)s AND scheduled_at >= %(late)s)
                       OR (status = 'sending' AND updated_at < %(stale)s))
                ORDER BY scheduled_at NULLS LAST, id
                LIMIT 1
                FOR UPDATE SKIP LOCKED)
            RETURNING *
            """,
            {"now": now, "late": late_cutoff, "stale": stale_cutoff, "bid": broadcast_id},
        )
        return cur.fetchone()


def mark_missed_sync(conn, now: datetime) -> List[str]:
    """Scheduled broadcasts more than BROADCAST_MAX_LATE_HOURS past their time are never sent: status `missed` (can be edited and re-sent)."""
    with _cursor(conn) as cur:
        cur.execute("UPDATE broadcast SET status = 'missed', updated_at = %s "
                    "WHERE status = 'scheduled' AND deleted_at IS NULL AND scheduled_at < %s RETURNING broadcast_id",
                    (now, now - timedelta(hours=max_late_hours())))
        return [r["broadcast_id"] for r in cur.fetchall()]


_RECOUNT = """
    (SELECT COUNT(*) FROM broadcast_recipient WHERE broadcast_id = %(bid)s) AS total,
    (SELECT COUNT(*) FROM broadcast_recipient WHERE broadcast_id = %(bid)s AND push_status = 'sent') AS sent,
    (SELECT COUNT(*) FROM broadcast_recipient WHERE broadcast_id = %(bid)s AND push_status = 'failed') AS failed,
    (SELECT COUNT(*) FROM broadcast_recipient WHERE broadcast_id = %(bid)s AND push_status = 'no_device') AS nod
"""


def resolve_recipients_sync(conn, row: Dict[str, Any], now: datetime) -> int:
    """Insert the audience of a FIRST send into broadcast_recipient (a re-send keeps the recipients it has). Returns the recipient count."""
    sql, params = build_audience_query(row["audience_role"], row["filters"] or {}, _today(), "recipients")
    with _cursor(conn) as cur:
        cur.execute("INSERT INTO broadcast_recipient (broadcast_id, user_id, org_id, role_id) "
                    "SELECT %s, q.user_id, q.org_id, q.role_id FROM (" + sql + ") q ON CONFLICT (broadcast_id, user_id) DO NOTHING",
                    [row["broadcast_id"]] + params)
        cur.execute("UPDATE broadcast SET recipient_count = (SELECT COUNT(*) FROM broadcast_recipient WHERE broadcast_id = %s), "
                    "updated_at = %s WHERE broadcast_id = %s RETURNING recipient_count", (row["broadcast_id"], now, row["broadcast_id"]))
        return int(cur.fetchone()["recipient_count"])


def next_page_sync(conn, broadcast_id: str, limit: int) -> Optional[List[str]]:
    """The next recipients without a push status, or None when the broadcast is deleted / no longer `sending` (stop)."""
    with _cursor(conn) as cur:
        cur.execute("SELECT status, deleted_at FROM broadcast WHERE broadcast_id = %s", (broadcast_id,))
        row = cur.fetchone()
        if not row or row["deleted_at"] is not None or row["status"] != "sending":
            return None
        cur.execute("SELECT user_id FROM broadcast_recipient WHERE broadcast_id = %s AND push_status IS NULL ORDER BY id LIMIT %s",
                    (broadcast_id, limit))
        return [r["user_id"] for r in cur.fetchall()]


def save_page_sync(conn, broadcast_id: str, statuses: Dict[str, str], now: datetime) -> None:
    """Store the push result of one page, refresh the counts and the heartbeat (`updated_at`)."""
    with _cursor(conn) as cur:
        for status in ("sent", "failed", "no_device"):
            ids = [u for u, s in statuses.items() if s == status]
            if ids:
                cur.execute("UPDATE broadcast_recipient SET push_status = %s, pushed_at = %s "
                            "WHERE broadcast_id = %s AND user_id = ANY(%s) AND push_status IS NULL", (status, now, broadcast_id, ids))
        cur.execute(f"UPDATE broadcast b SET recipient_count = c.total, push_sent = c.sent, push_failed = c.failed, no_device = c.nod, "
                    f"updated_at = %(now)s FROM (SELECT {_RECOUNT}) c WHERE b.broadcast_id = %(bid)s",
                    {"bid": broadcast_id, "now": now})


def finish_sync(conn, broadcast_id: str, now: datetime) -> bool:
    """The last page is done: recompute the counts, status `sent`, last_sent_at, send_count + 1. False when the broadcast was deleted meanwhile."""
    with _cursor(conn) as cur:
        cur.execute(f"UPDATE broadcast b SET status = 'sent', last_sent_at = %(now)s, send_count = b.send_count + 1, updated_at = %(now)s, "
                    f"recipient_count = c.total, push_sent = c.sent, push_failed = c.failed, no_device = c.nod "
                    f"FROM (SELECT {_RECOUNT}) c WHERE b.broadcast_id = %(bid)s AND b.status = 'sending' AND b.deleted_at IS NULL "
                    f"RETURNING b.broadcast_id", {"bid": broadcast_id, "now": now})
        return cur.fetchone() is not None


def mark_no_audience_sync(conn, broadcast_id: str, now: datetime) -> None:
    with _cursor(conn) as cur:
        cur.execute("UPDATE broadcast SET status = 'missed', updated_at = %s WHERE broadcast_id = %s AND status = 'sending' "
                    "AND deleted_at IS NULL", (now, broadcast_id))


async def push_page(user_ids: List[str], title: str, body: str, data: Dict[str, str], image_url: Optional[str]) -> Dict[str, str]:
    """Push one page: {user_id: sent | failed | no_device}. Never raises (an unexpected error counts as `failed` for that user)."""
    tokens = await asyncio.to_thread(push_service.get_users_tokens, user_ids)
    statuses: Dict[str, str] = {}
    gate = asyncio.Semaphore(PUSH_CONCURRENCY)

    async def one(uid: str) -> None:
        user_tokens = tokens.get(uid) or []
        if not user_tokens:
            statuses[uid] = push_status_for(0, 0)
            return
        async with gate:
            try:
                accepted = await push_service.send_push_to_tokens(user_tokens, title, body, data, image_url=image_url)
            except Exception as exc:
                logger.warning("broadcast: push to %s raised %s", uid, exc)
                accepted = 0
        statuses[uid] = push_status_for(len(user_tokens), int(accepted or 0))

    await asyncio.gather(*(one(u) for u in user_ids))
    return statuses


async def run_broadcast(row: Dict[str, Any]) -> Optional[str]:
    """Send ONE claimed broadcast (status `sending`). Returns "sent", "stopped" (deleted meanwhile), "missed" (no recipients) or None
    (already being sent by this process). A crash leaves the row `sending`; after STALE_SENDING_MINUTES it is claimed and resumed."""
    bid = row["broadcast_id"]
    if bid in _running_ids:
        return None
    _running_ids.add(bid)
    try:
        if int(row.get("send_count") or 0) == 0:
            count = await asyncio.to_thread(_run, "resolve recipients", lambda c: resolve_recipients_sync(c, row, _now()), http=False)
            logger.info("broadcast: %s audience resolved: %d recipient(s)", bid, count)
            if count == 0:
                await asyncio.to_thread(_run, "no audience", lambda c: mark_no_audience_sync(c, bid, _now()), http=False)
                logger.warning("broadcast: %s has no recipients at send time: marked missed", bid)
                return "missed"
        image_url = None
        if row.get("image_key"):
            image_url = push_service.push_image_for(image_content_type(row["image_key"]), _s3_presign(row["image_key"]))
        title, body = row["title"], push_body(row["body"])
        data = {"type": "broadcast", "broadcast_id": bid, "url": row.get("link_url") or ""}
        while True:
            page = await asyncio.to_thread(_run, "next page", lambda c: next_page_sync(c, bid, PAGE_SIZE), http=False)
            if page is None:
                logger.info("broadcast: %s stopped (deleted or no longer sending)", bid)
                return "stopped"
            if not page:
                break
            statuses = await push_page(page, title, body, data, image_url)
            await asyncio.to_thread(_run, "save page", lambda c: save_page_sync(c, bid, statuses, _now()), http=False)
        done = await asyncio.to_thread(_run, "finish", lambda c: finish_sync(c, bid, _now()), http=False)
        logger.info("broadcast: %s %s", bid, "sent" if done else "finished after it was deleted")
        return "sent" if done else "stopped"
    finally:
        _running_ids.discard(bid)


async def _claim_and_run(broadcast_id: str, claim: bool) -> None:
    """Background run of one broadcast (send now / re-send). Never raises: a failure is logged and the row is resumed later."""
    try:
        if claim:
            row = await asyncio.to_thread(_run, "claim", lambda c: claim_sync(c, _now(), broadcast_id), http=False)
        else:
            def fetch(conn):
                with _cursor(conn) as cur:
                    cur.execute("SELECT * FROM broadcast WHERE broadcast_id = %s AND status = 'sending' AND deleted_at IS NULL",
                                (broadcast_id,))
                    return cur.fetchone()
            row = await asyncio.to_thread(_run, "fetch", fetch, http=False)
        if row:
            await run_broadcast(dict(row))
    except Exception:
        logger.exception("broadcast: sending %s failed (it is resumed after %d minutes)", broadcast_id, STALE_SENDING_MINUTES)


def _spawn(coro) -> "asyncio.Task":
    task = asyncio.get_running_loop().create_task(coro)
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)
    return task


def start_background(broadcast_id: str, *, claim: bool) -> None:
    """Start sending one broadcast now, without waiting for the next scheduler tick (the request does not wait for the push)."""
    try:
        _spawn(_claim_and_run(broadcast_id, claim))
    except RuntimeError:                                         # no running event loop: the scheduler tick sends it
        logger.warning("broadcast: no event loop to start %s now; the next scheduler tick sends it", broadcast_id)


# ═══════════════════ the scheduler ═══════════════════
async def tick(now: Optional[datetime] = None, *, runner: Optional[Callable] = None, wait: bool = False) -> Dict[str, Any]:
    """One due check: scheduled broadcasts too late become `missed`; due (and crashed) ones are claimed and sent, each in its own task.
    `runner(row)` replaces run_broadcast (tests); `wait=True` awaits the runs instead of spawning them."""
    now = now or _now()
    runner = runner or run_broadcast
    missed = await asyncio.to_thread(_run, "missed sweep", lambda c: mark_missed_sync(c, now), http=False)
    for bid in missed:
        logger.info("broadcast: %s is more than %.1f h late: marked missed", bid, max_late_hours())
    claimed: List[str] = []
    while wait or len(_running_tasks) < MAX_PARALLEL_BROADCASTS:
        row = await asyncio.to_thread(_run, "claim", lambda c: claim_sync(c, now), http=False)
        if not row:
            break
        claimed.append(row["broadcast_id"])
        logger.info("broadcast: %s claimed for sending", row["broadcast_id"])
        if wait:
            await _guarded(runner, dict(row))
        else:
            _spawn(_guarded(runner, dict(row)))
    return {"missed": missed, "claimed": claimed}


async def _guarded(runner: Callable, row: Dict[str, Any]) -> None:
    try:
        await runner(row)
    except Exception:
        logger.exception("broadcast: sending %s failed (it is resumed after %d minutes)", row.get("broadcast_id"), STALE_SENDING_MINUTES)


async def scheduler_loop(interval: Optional[float] = None) -> None:
    """Ticks forever; one failing tick (or broadcast) never ends the loop."""
    interval = interval or scheduler_interval()
    logger.info("broadcast: scheduler started (every %ss, late limit %sh)", interval, max_late_hours())
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _tables_missing(exc):
                _log_tables_missing("scheduler")
            else:
                logger.exception("broadcast: scheduler tick failed")
        await asyncio.sleep(interval)


_scheduler_task: Optional["asyncio.Task"] = None


def _under_pytest() -> bool:
    return "pytest" in sys.modules


def start_scheduler(force: bool = False) -> Optional["asyncio.Task"]:
    """Start the background loop (app start-up hook). Off when BROADCAST_SCHEDULER=0, and never under pytest (a loaded `pytest` module) unless `force`."""
    global _scheduler_task
    if not force and (not scheduler_enabled() or _under_pytest()):
        logger.info("broadcast: scheduler is off")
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


# ═══════════════════ 4. app side ═══════════════════
def _ids(user_id: str, org_id: str) -> Tuple[str, str]:
    user_id, org_id = (user_id or "").strip(), (org_id or "").strip()
    if not user_id or not org_id:
        raise _bad("user_id and org_id are required")
    return user_id, org_id


# a customer sees a broadcast only while it is being sent / was sent and has not been deleted
_VISIBLE = "b.deleted_at IS NULL AND b.status IN ('sending', 'sent')"


def inbox_sync(conn, user_id: str, org_id: str, limit: int, before_id: Optional[int]) -> Dict[str, Any]:
    params: list = [user_id, org_id]
    cursor_sql = ""
    if before_id is not None:
        cursor_sql = "AND r.id < %s"
        params.append(before_id)
    with _cursor(conn) as cur:
        cur.execute(
            f"""
            SELECT r.id, r.read_at, r.created_at, b.broadcast_id, b.title, b.body, b.image_key, b.link_url, b.link_label,
                   b.last_sent_at, b.send_count
            FROM broadcast_recipient r JOIN broadcast b ON b.broadcast_id = r.broadcast_id
            WHERE r.user_id = %s AND r.org_id = %s AND {_VISIBLE} {cursor_sql}
            ORDER BY r.id DESC LIMIT %s
            """,
            params + [limit + 1],
        )
        rows = cur.fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    items = [{
        "broadcast_id": r["broadcast_id"], "title": r["title"], "body": r["body"], "image_url": _s3_presign(r["image_key"]),
        "link_url": r["link_url"], "link_label": r["link_label"],
        "sent_at": _iso(r["last_sent_at"] or r["created_at"]), "edited": int(r["send_count"] or 0) > 1,
        "read": r["read_at"] is not None,
    } for r in rows]
    return {"items": items, "next_before_id": rows[-1]["id"] if more and rows else None}


async def app_inbox(user_id: str, org_id: str, limit: int = 30, before_id: Optional[int] = None) -> Dict[str, Any]:
    user_id, org_id = _ids(user_id, org_id)
    limit = max(1, min(int(limit or 30), 100))
    return await asyncio.to_thread(_run, "inbox", lambda conn: inbox_sync(conn, user_id, org_id, limit, before_id),
                                   if_missing={"items": [], "next_before_id": None})


def unread_sync(conn, user_id: str, org_id: str) -> int:
    with _cursor(conn) as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM broadcast_recipient r JOIN broadcast b ON b.broadcast_id = r.broadcast_id "
                    f"WHERE r.user_id = %s AND r.org_id = %s AND r.read_at IS NULL AND {_VISIBLE}", (user_id, org_id))
        return int(cur.fetchone()["n"])


async def app_unread_count(user_id: str, org_id: str) -> Dict[str, int]:
    user_id, org_id = _ids(user_id, org_id)
    unread = await asyncio.to_thread(_run, "unread count", lambda conn: unread_sync(conn, user_id, org_id), if_missing=0)
    return {"unread": unread}


def mark_read_sync(conn, user_id: str, org_id: str, broadcast_id: str, now: datetime) -> None:
    with _cursor(conn) as cur:
        cur.execute(
            f"UPDATE broadcast_recipient r SET read_at = COALESCE(r.read_at, %s) FROM broadcast b "
            f"WHERE b.broadcast_id = r.broadcast_id AND r.broadcast_id = %s AND r.user_id = %s AND r.org_id = %s AND {_VISIBLE} "
            f"RETURNING r.id", (now, broadcast_id, user_id, org_id))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail=MSG_NOT_FOUND)


async def app_mark_read(req: AppReadRequest) -> Dict[str, bool]:
    user_id, org_id = _ids(req.user_id, req.org_id)
    await asyncio.to_thread(_run, "mark read", lambda conn: mark_read_sync(conn, user_id, org_id, req.broadcast_id, _now()))
    return {"success": True}


def mark_all_read_sync(conn, user_id: str, org_id: str, now: datetime) -> int:
    with _cursor(conn) as cur:
        cur.execute(
            f"UPDATE broadcast_recipient r SET read_at = %s FROM broadcast b "
            f"WHERE b.broadcast_id = r.broadcast_id AND r.user_id = %s AND r.org_id = %s AND r.read_at IS NULL AND {_VISIBLE}",
            (now, user_id, org_id))
        return cur.rowcount or 0


async def app_mark_all_read(req: AppReadAllRequest) -> Dict[str, Any]:
    user_id, org_id = _ids(req.user_id, req.org_id)
    updated = await asyncio.to_thread(_run, "mark all read", lambda conn: mark_all_read_sync(conn, user_id, org_id, _now()))
    return {"success": True, "updated": updated}
