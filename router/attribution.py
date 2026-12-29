"""Which ad platform a new company came from: Meta (Facebook / Instagram) or Google ads.

  POST /attribution/install            the app reports it ONCE, right after a company registers (Android: the Google Play install
                                       referrer). Companies only; the first report of a company wins.
  GET  /attribution/reports/ad-attribution   operator report: per platform / campaign / ad set or ad group / ad: registered, trial and paying
                                       companies, revenue, plan mix, retention (by registration date or by payment date).
  GET  /attribution/reports/daily      operator report: companies registered per India day, by where they came from (Console > Growth).
  GET  /attribution/reports/revenue-daily   operator report: revenue per India day, by where the paying company came from.
  GET  /attribution/reports/meta-events     operator report: health of the server events sent to Meta (meta_event_log).
  POST /attribution/meta               a stub for the app builds already in the stores (the first Meta tracking was removed): it
                                       reads and writes nothing and always answers success.

What the app may send: the raw Google Play install-referrer string in `referrer` (this module reads the values out of it) and / or the
explicit fields platform, campaign_id, adset_id, ad_id, click_id, utm_*.

THE AD LINK CONVENTION (so the ids arrive; put these values, percent-encoded, in the Play Store link's `referrer=` parameter):
  Meta    utm_source=facebook&utm_medium=paid&utm_campaign={{campaign.id}}&utm_term={{adset.id}}&utm_content={{ad.id}}
  Google  utm_source=google&utm_medium=cpc&utm_campaign={campaignid}&utm_term={adgroupid}&utm_content={creative}&gclid={gclid}
so utm_campaign = campaign id, utm_term = ad set / ad group id, utm_content = ad id.

An iPhone gives the app no install referrer, so iPhone installs are not attributed here (use App Store campaign links: pt= / ct=).
Meta App Promotion (installs / engagement) campaigns send their own values instead (utm_source=apps.facebook.com, utm_campaign=fb4a, an encrypted
JSON block in utm_content): they map to platform meta, the encrypted block is not stored as an ad id, and the real campaign and ad ids stay in
Meta Ads Manager.
This counts companies that registered, not raw installs: raw installs stay in Google Play Console, Meta Ads Manager and Google Ads.
"""
import logging
import re
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, unquote

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from psycopg2.extras import RealDictCursor

from core_functions.db_function import get_db_connection, return_connection
from core_functions.operator_auth import require_operator
from utils.timezone import IST, ist_today

router = APIRouter(prefix="/attribution", tags=["attribution"])
logger = logging.getLogger(__name__)

PLATFORMS = ("meta", "google", "other", "organic")
# utm_source -> the ad platform
_SOURCE_PLATFORM = {
    "facebook": "meta", "fb": "meta", "instagram": "meta", "ig": "meta", "meta": "meta", "meta_ads": "meta",
    # Meta App Promotion (Engagement / Installs) puts the host that showed the ad in utm_source, not the word "facebook"
    "apps.facebook.com": "meta", "facebook.com": "meta", "www.facebook.com": "meta", "m.facebook.com": "meta",
    "l.facebook.com": "meta", "lm.facebook.com": "meta", "fb.com": "meta", "instagram.com": "meta", "www.instagram.com": "meta",
    "l.instagram.com": "meta", "messenger": "meta", "audience_network": "meta",
    "google": "google", "googleads": "google", "google_ads": "google", "adwords": "google", "gads": "google", "youtube": "google",
}
_GOOGLE_CLICK_KEYS = ("gclid", "gbraid", "wbraid")
_ORGANIC_SOURCES = {"", "organic", "google-play", "(not set)", "(direct)", "direct"}
_UTM = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
OWNER_ROLE = 1

GROUPS = {                      # ?group_by= -> the columns the report is grouped by (after the platform)
    "platform": [],
    "campaign": ["campaign_id"],
    "adset": ["campaign_id", "adset_id"],
    "ad": ["campaign_id", "adset_id", "ad_id"],
}


class InstallAttribution(BaseModel):
    user_id:      str = Field(..., min_length=1, max_length=64)
    referrer:     Optional[str] = Field(None, max_length=2000)
    platform:     Optional[str] = Field(None, max_length=20)
    campaign_id:  Optional[str] = Field(None, max_length=255)
    adset_id:     Optional[str] = Field(None, max_length=255)
    ad_id:        Optional[str] = Field(None, max_length=255)
    click_id:     Optional[str] = Field(None, max_length=255)
    utm_source:   Optional[str] = Field(None, max_length=255)
    utm_medium:   Optional[str] = Field(None, max_length=255)
    utm_campaign: Optional[str] = Field(None, max_length=255)
    utm_content:  Optional[str] = Field(None, max_length=255)
    utm_term:     Optional[str] = Field(None, max_length=255)


class LegacyAttribution(BaseModel):
    user_id: str = ""


# ── reading what the app sent ───────────────────────────────────────────────────────────────────────────────────────────
def _clean(value, limit: int = 255) -> Optional[str]:
    """Text without control characters, trimmed and cut to the column size; None when nothing is left."""
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f]", "", str(value)).strip()
    return text[:limit] or None


def _id_value(value: Optional[str]) -> Optional[str]:
    """An ad id as stored. Meta App Promotion sends an encrypted JSON blob (starts with `{`) in utm_content: it is not an id, and one
    unique value per company would make every company its own row in the ad table, so it is dropped (the raw referrer keeps it)."""
    if value and value.lstrip()[:1] in ("{", "["):
        return None
    return value


def parse_referrer(raw) -> Dict[str, str]:
    """The key=value pairs of a Google Play install-referrer string (lower-cased keys, first value wins). {} when unreadable."""
    text = _clean(raw, 1000)
    if not text:
        return {}
    if "=" not in text and "%3d" in text.lower():      # percent-encoded once more on the way
        text = unquote(text)
    try:
        pairs = parse_qsl(text.lstrip("?"), keep_blank_values=False, max_num_fields=40)
    except ValueError:                                  # more fields than allowed
        return {}
    found: Dict[str, str] = {}
    for key, value in pairs:
        found.setdefault(key.strip().lower(), value)
    return found


def normalise(data: InstallAttribution) -> Dict[str, Optional[str]]:
    """The values to store: the explicit fields first, the install-referrer string for whatever is missing, and the platform."""
    ref = parse_referrer(data.referrer)

    def pick(explicit, *keys) -> Optional[str]:
        value = _clean(explicit)
        if value:
            return value
        for key in keys:
            value = _clean(ref.get(key))
            if value:
                return value
        return None

    utm = {name: pick(getattr(data, name), name) for name in _UTM}
    google_click = next((_clean(ref.get(k)) for k in _GOOGLE_CLICK_KEYS if _clean(ref.get(k))), None)
    facebook_click = _clean(ref.get("fbclid"))
    source = (utm["utm_source"] or "").lower()
    medium = (utm["utm_medium"] or "").lower()

    explicit = (_clean(data.platform) or "").lower()
    if explicit in PLATFORMS:
        platform = explicit
    elif source in _SOURCE_PLATFORM:
        platform = _SOURCE_PLATFORM[source]
    elif google_click:
        platform = "google"
    elif facebook_click:
        platform = "meta"
    elif medium == "organic" or source in _ORGANIC_SOURCES:
        platform = "organic"
    else:
        platform = "other"

    return {
        "platform": platform,
        "campaign_id": _id_value(pick(data.campaign_id, "campaign_id", "campaignid", "utm_campaign")),
        "adset_id": _id_value(pick(data.adset_id, "adset_id", "adgroupid", "ad_group_id", "utm_term")),
        "ad_id": _id_value(pick(data.ad_id, "ad_id", "creative", "utm_content")),
        "click_id": _clean(data.click_id) or google_click or facebook_click,
        "source": utm["utm_source"] or platform,
        "referrer": _clean(data.referrer, 1000),
        **utm,
    }


def install_source_of(platform: str) -> str:
    """The value written to users.install_source (the broadcast 'Install source' filter and the analytics breakdown)."""
    return "organic" if platform == "organic" else f"{platform}_ad"


# ── saving ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
@router.post("/install")
async def save_install_attribution(data: InstallAttribution):
    """
    Record where a newly registered company came from. Only a company owner (role 1) can be reported, and only once: the first
    report wins, a repeat is acknowledged and ignored. Also fills users.install_source when it is still empty.
    """
    values = normalise(data)
    values["user_id"] = data.user_id
    values["install_source"] = install_source_of(values["platform"])
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("SELECT role_id FROM users WHERE user_id = %s", (data.user_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        if row["role_id"] != OWNER_ROLE:
            raise HTTPException(status_code=403, detail="Only a company owner can be reported")

        cursor.execute(
            """
            INSERT INTO install_attribution
                (user_id, platform, campaign_id, adset_id, ad_id, click_id, source,
                 utm_source, utm_medium, utm_campaign, utm_content, utm_term, referrer)
            VALUES
                (%(user_id)s, %(platform)s, %(campaign_id)s, %(adset_id)s, %(ad_id)s, %(click_id)s, %(source)s,
                 %(utm_source)s, %(utm_medium)s, %(utm_campaign)s, %(utm_content)s, %(utm_term)s, %(referrer)s)
            ON CONFLICT (user_id) DO NOTHING
            """,
            values,
        )
        if cursor.rowcount == 0:
            conn.rollback()
            return {"success": True, "message": "Already recorded", "recorded": False}
        cursor.execute(
            "UPDATE users SET install_source = %(install_source)s "
            "WHERE user_id = %(user_id)s AND COALESCE(btrim(install_source), '') = ''",
            values,
        )
        conn.commit()
        return {"success": True, "message": "Recorded", "recorded": True, "platform": values["platform"]}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        logger.error("[Attribution] save failed: %s", exc)
        raise HTTPException(status_code=500, detail="The install source could not be saved")
    finally:
        cursor.close()
        return_connection(conn)


@router.post("/meta")
async def legacy_attribution(data: LegacyAttribution):
    """For the app builds already in the stores (they call this after a registration and ignore the answer): accepted and ignored."""
    return {"success": True, "message": "Attribution saved"}




def _day(value: Optional[str], name: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date like 2026-12-31")


# ── reports (operator only; Console > Growth) ───────────────────────────────────────────────────────────────────────────
# Every number comes from our own database: users (owners, role 1), install_attribution, free_trial, gen_invoices (one row per paid
# payment), gen_orders (purchase_mode) and app_event. Days are India (IST) days. Only company OWNERS count, staff and managers never.
DATE_MODES = ("registration", "payment")
_IST_DAY = "((%s AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')::date"
_PAY_CTE = (
    "pay AS (SELECT gi.id, gi.org_id, gi.base_amount, gi.total_amount, gi.plan_name, " + (_IST_DAY % "gi.payment_date") + " AS pay_day, "
    # a first order = the order says 'new'; an older order with no purchase_mode is the company's earliest invoice
    "COALESCE(ord.purchase_mode = 'new' OR (ord.purchase_mode IS NULL AND NOT EXISTS ("
    "SELECT 1 FROM gen_invoices e WHERE e.org_id = gi.org_id AND (e.payment_date, e.id) < (gi.payment_date, gi.id))), false) AS is_first "
    "FROM gen_invoices gi LEFT JOIN gen_orders ord ON ord.razorpay_order_id = gi.razorpay_order_id)"
)
_OWNERS_CTE = (
    "owners AS (SELECT u.user_id, u.org_id, u.status, u.created_at AT TIME ZONE 'UTC' AS reg_ts, " + (_IST_DAY % "u.created_at") + " AS reg_day "
    "FROM users u WHERE u.role_id = 1 AND u.created_at IS NOT NULL)"
)
_STAFF_CTE = (       # staff and managers of an organisation; a manager's staff belong to the organisation of that manager
    "staff AS (SELECT COALESCE(m.parent_id, s.parent_id) AS org_id, COUNT(*) AS staff FROM users s "
    "LEFT JOIN users m ON m.user_id = s.manager_id AND s.parent_id = s.manager_id "
    "WHERE s.role_id IN (2, 3) AND s.status = 1 GROUP BY 1)"
)
_RETENTION_DAYS = (7, 30)


def _range_sql(column: str, day_from: Optional[date], day_to: Optional[date]) -> str:
    parts = []
    if day_from:
        parts.append(f"{column} >= %(day_from)s")
    if day_to:
        parts.append(f"{column} <= %(day_to)s")
    return " AND ".join(parts)


def _cohort_ctes(mode: str, day_from: Optional[date], day_to: Optional[date], retention: bool) -> str:
    """WITH ...: `co` = one row per company OWNER in the cohort, with what it paid. Registration mode: owners that registered in the
    range and ALL they ever paid. Payment mode: owners that paid in the range (whenever they registered) and what they paid in it."""
    registration = mode == "registration"
    pay_range = "" if registration else _range_sql("pay_day", day_from, day_to)
    pay_in = "pay_in AS (SELECT * FROM pay" + (f" WHERE {pay_range}" if pay_range else "") + ")"
    cohort = _range_sql("o.reg_day", day_from, day_to) if registration else "p.org_id IS NOT NULL"
    flags = ""
    for n in _RETENTION_DAYS:
        due = f"o.reg_ts + interval '{n} days' <= now()"
        used = f"EXISTS (SELECT 1 FROM app_event ev WHERE ev.org_id = o.org_id AND ev.event_time >= o.reg_ts + interval '{n} days')"
        if registration and retention:
            flags += f", CASE WHEN {due} THEN 1 ELSE 0 END AS due_{n}, CASE WHEN {due} AND o.status = 1 AND {used} THEN 1 ELSE 0 END AS act_{n}"
        else:
            flags += f", NULL::int AS due_{n}, NULL::int AS act_{n}"
    days_to_pay = "(fp.first_pay_day - o.reg_day)" if registration else "NULL::int"
    return (
        "WITH " + _PAY_CTE + ", " + pay_in + ", " + _OWNERS_CTE + ", " + _STAFF_CTE + ", "
        "first_pay AS (SELECT org_id, MIN(pay_day) AS first_pay_day FROM pay GROUP BY org_id), "
        "org_pay AS (SELECT org_id, COUNT(*) AS payments, SUM(base_amount) AS revenue, SUM(total_amount) AS collected, "
        "SUM(base_amount) FILTER (WHERE is_first) AS first_order_revenue FROM pay_in GROUP BY org_id), "
        "co AS (SELECT o.org_id, o.status, a.user_id IS NOT NULL AS attributed, a.platform, a.campaign_id, a.adset_id, a.ad_id, "
        "ft.org_id IS NOT NULL AS had_trial, COALESCE(p.payments, 0) AS payments, COALESCE(p.revenue, 0) AS revenue, "
        "COALESCE(p.collected, 0) AS collected, COALESCE(p.first_order_revenue, 0) AS first_order_revenue, "
        f"COALESCE(st.staff, 0) AS staff, {days_to_pay} AS days_to_pay{flags} "
        "FROM owners o LEFT JOIN install_attribution a ON a.user_id = o.user_id LEFT JOIN free_trial ft ON ft.org_id = o.org_id "
        "LEFT JOIN org_pay p ON p.org_id = o.org_id LEFT JOIN first_pay fp ON fp.org_id = o.org_id LEFT JOIN staff st ON st.org_id = o.org_id"
        + (f" WHERE {cohort}" if cohort else "") + ") "
    )


def _group_sql(group_by: str) -> str:
    return ", ".join(["co.attributed", "co.platform"] + [f"co.{c}" for c in GROUPS[group_by]])


def _performance_sql(group_by: str, mode: str, day_from, day_to, retention: bool) -> str:
    return (
        _cohort_ctes(mode, day_from, day_to, retention) +
        f"SELECT {_group_sql(group_by)}, COUNT(*) AS companies, "
        "COUNT(CASE WHEN co.status = 1 THEN 1 END) AS active, "
        "COUNT(*) FILTER (WHERE co.had_trial) AS trial_companies, "
        "COUNT(*) FILTER (WHERE co.payments > 0) AS paying_companies, "
        "COUNT(*) FILTER (WHERE co.had_trial AND co.payments > 0) AS trial_paying, "
        "SUM(co.payments) AS payments, SUM(co.revenue) AS revenue, SUM(co.collected) AS collected, "
        "SUM(co.first_order_revenue) AS first_order_revenue, "
        "SUM(co.days_to_pay) AS days_sum, COUNT(co.days_to_pay) AS days_n, SUM(co.staff) AS staff_sum, "
        "SUM(co.due_7) AS due_7, SUM(co.act_7) AS act_7, SUM(co.due_30) AS due_30, SUM(co.act_30) AS act_30 "
        f"FROM co GROUP BY {_group_sql(group_by)}"
    )


def _plan_mix_sql(group_by: str, mode: str, day_from, day_to) -> str:
    return (
        _cohort_ctes(mode, day_from, day_to, False) +
        f"SELECT {_group_sql(group_by)}, COALESCE(NULLIF(btrim(pi.plan_name), ''), 'Unknown') AS plan_name, COUNT(*) AS plan_payments "
        f"FROM pay_in pi JOIN co ON co.org_id = pi.org_id GROUP BY {_group_sql(group_by)}, "
        "COALESCE(NULLIF(btrim(pi.plan_name), ''), 'Unknown')"
    )


def _num(value) -> float:
    return float(value or 0)


def _money(value) -> float:
    return round(_num(value), 2)


def _pct(part, whole) -> Optional[float]:
    return round(100.0 * part / whole, 1) if whole else None


def _add(total: Dict[str, float], raw: dict) -> None:
    for key in _RAW_KEYS:
        total[key] = total.get(key, 0) + _num(raw.get(key))
    for key in _RAW_OPTIONAL:                       # stay None when no row had a value (the figure does not apply)
        if raw.get(key) is not None:
            total[key] = (total.get(key) or 0) + _num(raw.get(key))


_RAW_KEYS = ("companies", "active", "trial_companies", "paying_companies", "trial_paying", "payments", "revenue", "collected",
             "first_order_revenue", "days_sum", "days_n", "staff_sum")
_RAW_OPTIONAL = ("due_7", "act_7", "due_30", "act_30")


def _derive(raw: dict, mode: str, plan_mix: Optional[Dict[str, int]] = None) -> dict:
    """The figures of one row (or of a sum of rows) as the API shows them. `revenue` is net of GST (invoice base_amount), `collected`
    includes GST (invoice total_amount). Cohort figures (registered, trial, conversion, ARPU, days, active at 7 / 30 days) exist only
    in registration mode: in payment mode the cohort is 'paid in the period' and they are None."""
    registration = mode == "registration"
    n = int(_num(raw.get("companies")))
    trial, trial_paying = int(_num(raw.get("trial_companies"))), int(_num(raw.get("trial_paying")))
    revenue, days_n = _num(raw.get("revenue")), int(_num(raw.get("days_n")))
    out = {
        "companies": n,
        "active": int(_num(raw.get("active"))),
        "registered": n if registration else None,
        "trial_companies": trial if registration else None,
        "paying_companies": int(_num(raw.get("paying_companies"))),
        "trial_to_paid_pct": _pct(trial_paying, trial) if registration else None,
        "payments": int(_num(raw.get("payments"))),
        "revenue": _money(revenue),
        "collected": _money(raw.get("collected")),
        "first_order_revenue": _money(raw.get("first_order_revenue")),
        "revenue_per_registered": _money(revenue / n) if registration and n else None,
        "avg_days_to_first_payment": round(_num(raw.get("days_sum")) / days_n, 1) if registration and days_n else None,
        "avg_staff": round(_num(raw.get("staff_sum")) / n, 1) if n else None,
        "plan_mix": dict(sorted((plan_mix or {}).items())),
    }
    for n_days in _RETENTION_DAYS:
        due, act = raw.get(f"due_{n_days}"), raw.get(f"act_{n_days}")
        out[f"active_{n_days}"] = int(_num(act)) if registration and due is not None else None
        out[f"active_{n_days}_of"] = int(_num(due)) if registration and due is not None else None
    return out


def _undefined_table(exc: Exception) -> bool:
    return getattr(exc, "pgcode", None) == "42P01" or "does not exist" in str(exc)


def _performance(group_by: str, mode: str, day_from: Optional[date], day_to: Optional[date]) -> dict:
    params = {k: v for k, v in (("day_from", day_from), ("day_to", day_to)) if v}
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        retention = True
        try:
            cursor.execute(_performance_sql(group_by, mode, day_from, day_to, True), params)
        except Exception as exc:
            if not _undefined_table(exc):
                raise
            conn.rollback()                     # app_event (clickstream) is not installed yet: everything but active at 7 / 30 days
            retention = False
            cursor.execute(_performance_sql(group_by, mode, day_from, day_to, False), params)
        raw_rows = [dict(r) for r in cursor.fetchall()]
        cursor.execute(_plan_mix_sql(group_by, mode, day_from, day_to), params)
        mix_rows = [dict(r) for r in cursor.fetchall()]
    finally:
        cursor.close()
        return_connection(conn)

    columns = ["platform"] + GROUPS[group_by]
    key_of = lambda r: (bool(r.get("attributed")),) + tuple(r.get(c) for c in columns)       # noqa: E731
    mix: Dict[tuple, Dict[str, int]] = {}
    for r in mix_rows:
        mix.setdefault(key_of(r), {})[r["plan_name"]] = int(r["plan_payments"])

    every, lost, attributed_rows = {}, {}, []
    all_mix: Dict[str, int] = {}
    lost_mix: Dict[str, int] = {}
    for r in raw_rows:
        _add(every, r)
        plans = mix.get(key_of(r), {})
        for plan, count in plans.items():
            all_mix[plan] = all_mix.get(plan, 0) + count
        if r.get("attributed"):
            attributed_rows.append((r, plans))
        else:
            _add(lost, r)
            for plan, count in plans.items():
                lost_mix[plan] = lost_mix.get(plan, 0) + count
    return {"retention": retention, "rows": attributed_rows, "every": every, "lost": lost, "mix": all_mix, "lost_mix": lost_mix}


@router.get("/reports/ad-attribution", dependencies=[Depends(require_operator)])
async def ad_attribution_report(
    group_by: str = Query("campaign", description="platform | campaign | adset | ad"),
    platform: Optional[str] = Query(None, description="meta | google | other | organic"),
    date_from: Optional[str] = Query(None, alias="from", description="first India day, YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, alias="to", description="last India day, YYYY-MM-DD (included)"),
    date_mode: str = Query("registration", description="registration (default) | payment"),
):
    """
    How the ad platforms perform, per platform and (group_by) campaign / ad set or ad group / ad, from our own database.

    date_mode=registration (default): the companies whose OWNER registered in from..to (India days) and EVERYTHING they ever paid.
    date_mode=payment: the companies that paid in from..to (whenever they registered) and what they paid in it. Without from / to: all time.

    Per row: `companies` (registered; in payment mode the paying companies), `active` (the owner account is still active), registered,
    trial_companies, paying_companies, trial_to_paid_pct, revenue (net of GST), collected (with GST), first_order_revenue, payments,
    revenue_per_registered, avg_days_to_first_payment, active_7 / active_7_of and active_30 / active_30_of (used the app at least 7 / 30
    days after registering, of the companies that are old enough), avg_staff, plan_mix (payments per plan). The registered-company
    figures are None in payment mode. `totals` = companies per platform (unchanged). `summary` = every company of the selection,
    `unattributed` = the part of it with no recorded source (iPhone, older app builds), `coverage` = how much has a source.
    Rows only hold companies that have a source; the platform filter narrows rows and totals, not `summary`.
    """
    if group_by not in GROUPS:
        raise HTTPException(status_code=400, detail="group_by must be platform, campaign, adset or ad")
    if platform is not None and platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="platform must be meta, google, other or organic")
    if date_mode not in DATE_MODES:
        raise HTTPException(status_code=400, detail="date_mode must be registration or payment")
    day_from, day_to = _day(date_from, "from"), _day(date_to, "to")
    if day_from and day_to and day_to < day_from:
        raise HTTPException(status_code=400, detail="to must not be before from")
    try:
        found = _performance(group_by, date_mode, day_from, day_to)
    except Exception as exc:
        logger.error("[Attribution] report failed: %s", exc)
        raise HTTPException(status_code=500, detail="The report could not be built")

    columns = ["platform"] + GROUPS[group_by]
    rows = []
    for raw, plans in found["rows"]:
        if platform and raw.get("platform") != platform:
            continue
        rows.append({**{c: raw.get(c) for c in columns}, **_derive(raw, date_mode, plans)})
    if date_mode == "registration":
        rows.sort(key=lambda r: (-r["companies"], r["platform"] or "", [str(r.get(c) or "") for c in columns[1:]]))
    else:
        rows.sort(key=lambda r: (-r["revenue"], -r["companies"], r["platform"] or "", [str(r.get(c) or "") for c in columns[1:]]))
    totals: Dict[str, int] = {}
    for row in rows:
        totals[row["platform"]] = totals.get(row["platform"], 0) + int(row["companies"])

    summary = _derive(found["every"], date_mode, found["mix"])
    lost = _derive(found["lost"], date_mode, found["lost_mix"])
    coverage = {
        "companies": summary["companies"], "tracked": summary["companies"] - lost["companies"], "not_tracked": lost["companies"],
        "tracked_pct": _pct(summary["companies"] - lost["companies"], summary["companies"]),
        "revenue": summary["revenue"], "revenue_not_tracked": lost["revenue"],
        "revenue_tracked_pct": _pct(summary["revenue"] - lost["revenue"], summary["revenue"]),
    }
    return {
        "success": True, "group_by": group_by, "date_mode": date_mode,
        "from": day_from.isoformat() if day_from else None, "to": day_to.isoformat() if day_to else None,
        "data": rows, "totals": totals, "summary": summary, "unattributed": lost, "coverage": coverage,
        "retention_available": found["retention"],
    }


# ── revenue per day ─────────────────────────────────────────────────────────────────────────────────────────────────────
MAX_DAYS = 366
DEFAULT_DAYS = 30
_REVENUE_SELECT = (
    " COALESCE(a.platform, 'unknown') AS platform, COUNT(*) AS payments, COUNT(DISTINCT o.org_id) AS paying_companies, "
    "SUM(p.base_amount) AS revenue, SUM(p.total_amount) AS collected, "
    "COALESCE(SUM(p.base_amount) FILTER (WHERE p.is_first), 0) AS first_order_revenue "
)
_REVENUE_SQL = {
    # by the day the OWNER registered: everything the companies of that day ever paid
    "registration": "WITH " + _PAY_CTE + ", " + _OWNERS_CTE + " SELECT o.reg_day AS day," + _REVENUE_SELECT +
                    "FROM owners o JOIN pay p ON p.org_id = o.org_id LEFT JOIN install_attribution a ON a.user_id = o.user_id "
                    "WHERE o.reg_day >= %(day_from)s AND o.reg_day <= %(day_to)s GROUP BY o.reg_day, COALESCE(a.platform, 'unknown')",
    # by the day the payment was received, whenever the company registered
    "payment": "WITH " + _PAY_CTE + ", " + _OWNERS_CTE + " SELECT p.pay_day AS day," + _REVENUE_SELECT +
               "FROM pay p JOIN owners o ON o.org_id = p.org_id LEFT JOIN install_attribution a ON a.user_id = o.user_id "
               "WHERE p.pay_day >= %(day_from)s AND p.pay_day <= %(day_to)s GROUP BY p.pay_day, COALESCE(a.platform, 'unknown')",
}
_REVENUE_PLATFORMS = ("meta", "google", "other", "organic", "unknown")


def _range(date_from: Optional[str], date_to: Optional[str]):
    day_to = _day(date_to, "to") or ist_today()
    day_from = _day(date_from, "from") or (day_to - timedelta(days=DEFAULT_DAYS - 1))
    if day_to < day_from:
        raise HTTPException(status_code=400, detail="to must not be before from")
    if (day_to - day_from).days + 1 > MAX_DAYS:
        raise HTTPException(status_code=400, detail=f"The range can be at most {MAX_DAYS} days")
    return day_from, day_to


@router.get("/reports/revenue-daily", dependencies=[Depends(require_operator)])
async def revenue_daily_report(
    date_from: Optional[str] = Query(None, alias="from", description="first India day, YYYY-MM-DD (default: 29 days before `to`)"),
    date_to: Optional[str] = Query(None, alias="to", description="last India day, YYYY-MM-DD (default: today in India)"),
    date_mode: str = Query("registration", description="registration (default) | payment"),
):
    """
    Revenue per India day, split by where the paying company came from. Every day of the range is present (zeros filled), oldest first.
    date_mode=registration: a day = the companies whose owner registered that day, with EVERYTHING they ever paid (money that arrives
    later is added to the registration day, so a recent day can still grow). date_mode=payment: a day = the payments received that day.
    `revenue` is net of GST (invoice base_amount), `collected` includes GST. `by_platform` = revenue per source (unknown = no source).
    """
    if date_mode not in DATE_MODES:
        raise HTTPException(status_code=400, detail="date_mode must be registration or payment")
    day_from, day_to = _range(date_from, date_to)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute(_REVENUE_SQL[date_mode], {"day_from": day_from, "day_to": day_to})
        found = [dict(r) for r in cursor.fetchall()]
    except Exception as exc:
        logger.error("[Attribution] revenue report failed: %s", exc)
        raise HTTPException(status_code=500, detail="The report could not be built")
    finally:
        cursor.close()
        return_connection(conn)

    def blank() -> dict:
        return {"revenue": 0.0, "collected": 0.0, "first_order_revenue": 0.0, "payments": 0, "paying_companies": 0,
                "by_platform": {k: 0.0 for k in _REVENUE_PLATFORMS}}

    per_day: Dict[date, dict] = {}
    for r in found:
        d = per_day.setdefault(r["day"], blank())
        d["revenue"] += _num(r["revenue"]); d["collected"] += _num(r["collected"]); d["first_order_revenue"] += _num(r["first_order_revenue"])
        d["payments"] += int(r["payments"] or 0); d["paying_companies"] += int(r["paying_companies"] or 0)
        key = r["platform"] if r["platform"] in _REVENUE_PLATFORMS else "unknown"
        d["by_platform"][key] += _num(r["revenue"])

    def shown(d: dict) -> dict:
        return {**d, "revenue": _money(d["revenue"]), "collected": _money(d["collected"]),
                "first_order_revenue": _money(d["first_order_revenue"]), "by_platform": {k: _money(v) for k, v in d["by_platform"].items()}}

    days, totals = [], blank()
    for offset in range((day_to - day_from).days + 1):
        day = day_from + timedelta(days=offset)
        d = per_day.get(day) or blank()
        for key in ("revenue", "collected", "first_order_revenue", "payments", "paying_companies"):
            totals[key] += d[key]
        for key in _REVENUE_PLATFORMS:
            totals["by_platform"][key] += d["by_platform"][key]
        days.append({"day": day.isoformat(), **shown(d)})
    return {"success": True, "date_mode": date_mode, "from": day_from.isoformat(), "to": day_to.isoformat(),
            "days": days, "totals": shown(totals)}


# ── Meta server events: health (the meta_event_log table of the Meta Conversions API sender) ────────────────────────────
_META_STATUSES = ("pending", "sent", "failed", "skipped")
_META_COUNTS_SQL = (
    "SELECT status, event_name, COUNT(*) AS n, COALESCE(SUM(value), 0) AS value FROM meta_event_log "
    "WHERE created_at >= %(start)s AND created_at < %(end)s GROUP BY status, event_name"
)
_META_LAST_ERROR_SQL = (
    "SELECT event_name, last_error, attempts, created_at FROM meta_event_log "
    "WHERE created_at >= %(start)s AND created_at < %(end)s AND status = 'failed' AND COALESCE(btrim(last_error), '') <> '' "
    "ORDER BY created_at DESC, id DESC LIMIT 1"
)
_META_LAST_SENT_SQL = "SELECT MAX(sent_at) AS sent_at FROM meta_event_log WHERE status = 'sent'"


def _ist_bounds(day_from: date, day_to: date):
    start = datetime.combine(day_from, datetime.min.time(), tzinfo=IST)
    end = datetime.combine(day_to + timedelta(days=1), datetime.min.time(), tzinfo=IST)
    return start, end


def _iso(value) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


@router.get("/reports/meta-events", dependencies=[Depends(require_operator)])
async def meta_event_health_report(
    date_from: Optional[str] = Query(None, alias="from", description="first India day, YYYY-MM-DD (default: 29 days before `to`)"),
    date_to: Optional[str] = Query(None, alias="to", description="last India day, YYYY-MM-DD (default: today in India)"),
):
    """
    Health of the server events sent to Meta (the Conversions API): events created in from..to (India days) by status (pending / sent /
    failed / skipped) and by event name, the value of the sent ones, the last failure of the period and the time of the last event ever
    sent. Before the meta_event_log table exists the answer is `available: false` with zero counts and a note; it never fails for that.
    """
    day_from, day_to = _range(date_from, date_to)
    start, end = _ist_bounds(day_from, day_to)
    params = {"start": start, "end": end}
    counts = {s: 0 for s in _META_STATUSES}
    body = {"success": True, "available": True, "from": day_from.isoformat(), "to": day_to.isoformat(), "counts": counts, "total": 0,
            "sent_value": 0.0, "events": [], "last_error": None, "last_sent_at": None, "note": None}
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute(_META_COUNTS_SQL, params)
        by_event: Dict[str, dict] = {}
        for r in cursor.fetchall():
            status = r["status"] if r["status"] in _META_STATUSES else "pending"
            counts[status] += int(r["n"] or 0)
            item = by_event.setdefault(r["event_name"] or "unknown", {"event_name": r["event_name"] or "unknown", **{s: 0 for s in _META_STATUSES}})
            item[status] += int(r["n"] or 0)
            if status == "sent":
                body["sent_value"] += _num(r["value"])
        body["events"] = sorted(by_event.values(), key=lambda e: e["event_name"])
        cursor.execute(_META_LAST_ERROR_SQL, params)
        err = cursor.fetchone()
        if err:
            text = re.sub(r"[\x00-\x1f\x7f]", " ", str(err["last_error"] or "")).strip()[:300]
            body["last_error"] = {"event_name": err["event_name"], "message": text, "attempts": int(err["attempts"] or 0), "at": _iso(err["created_at"])}
        cursor.execute(_META_LAST_SENT_SQL)
        sent = cursor.fetchone()
        body["last_sent_at"] = _iso(sent["sent_at"]) if sent else None
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        if not _undefined_table(exc):
            logger.error("[Attribution] meta event health failed: %s", exc)
            raise HTTPException(status_code=500, detail="The report could not be built")
        body.update({"available": False, "events": [], "last_error": None, "last_sent_at": None, "sent_value": 0.0,
                     "note": "The Meta event log does not exist yet. Apply the database migration for it; until then nothing is sent."})
    finally:
        cursor.close()
        return_connection(conn)
    body["total"] = sum(counts.values())
    body["sent_value"] = _money(body["sent_value"])
    return body


# ── the per-day registrations report (Console > Growth) ──────────────────────────────────────────────────────────────────
_DAILY_SQL = (
    "WITH owners AS ("
    " SELECT u.user_id, u.org_id, ((u.created_at AT TIME ZONE 'UTC') AT TIME ZONE 'Asia/Kolkata')::date AS day"
    " FROM users u WHERE u.role_id = 1 AND u.created_at IS NOT NULL)"
    " SELECT o.day AS day, COUNT(*) AS registered,"
    " COUNT(CASE WHEN a.platform = 'meta' THEN 1 END) AS meta,"
    " COUNT(CASE WHEN a.platform = 'google' THEN 1 END) AS google,"
    " COUNT(CASE WHEN a.platform = 'other' THEN 1 END) AS other,"
    " COUNT(CASE WHEN a.platform = 'organic' THEN 1 END) AS organic,"
    " COUNT(CASE WHEN a.user_id IS NULL THEN 1 END) AS unknown,"
    " COUNT(CASE WHEN EXISTS (SELECT 1 FROM gen_orders g WHERE g.org_id = o.org_id AND g.status = 'PAID') THEN 1 END) AS paying"
    " FROM owners o LEFT JOIN install_attribution a ON a.user_id = o.user_id"
    " WHERE o.day >= %(day_from)s AND o.day <= %(day_to)s"
    " GROUP BY o.day ORDER BY o.day"
)
_COUNT_KEYS = ("registered", "meta", "google", "other", "organic", "unknown", "paying")


@router.get("/reports/daily", dependencies=[Depends(require_operator)])
async def daily_registrations_report(
    date_from: Optional[str] = Query(None, alias="from", description="first India day, YYYY-MM-DD (default: 29 days before `to`)"),
    date_to: Optional[str] = Query(None, alias="to", description="last India day, YYYY-MM-DD (default: today in India)"),
):
    """
    Companies that registered on each India day, and where they came from. Every day of the range is present (zeros filled), oldest first.
    `unknown` = registered without a recorded source (iPhone, older app builds); meta + google + other + organic + unknown = registered.
    `paying` = of the day's companies, those that have since paid for a plan. Registrations, not raw installs.
    """
    day_from, day_to = _range(date_from, date_to)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute(_DAILY_SQL, {"day_from": day_from, "day_to": day_to})
        found = {row["day"]: row for row in cursor.fetchall()}
    except Exception as exc:
        logger.error("[Attribution] daily report failed: %s", exc)
        raise HTTPException(status_code=500, detail="The report could not be built")
    finally:
        cursor.close()
        return_connection(conn)

    days, totals = [], {key: 0 for key in _COUNT_KEYS}
    for offset in range((day_to - day_from).days + 1):
        day = day_from + timedelta(days=offset)
        row = found.get(day) or {}
        counts = {key: int(row.get(key) or 0) for key in _COUNT_KEYS}
        for key in _COUNT_KEYS:
            totals[key] += counts[key]
        days.append({"day": day.isoformat(), **counts})
    return {"success": True, "from": day_from.isoformat(), "to": day_to.isoformat(), "days": days, "totals": totals}
