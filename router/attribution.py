"""Which ad platform a new company came from: Meta (Facebook / Instagram) or Google ads.

  POST /attribution/install            the app reports it ONCE, right after a company registers (Android: the Google Play install
                                       referrer). Companies only; the first report of a company wins.
  GET  /attribution/reports/ad-attribution   operator report: companies per platform / campaign / ad set or ad group / ad.
  GET  /attribution/reports/daily      operator report: companies registered per India day, by where they came from (Console > Growth).
  POST /attribution/meta               a stub for the app builds already in the stores (the first Meta tracking was removed): it
                                       reads and writes nothing and always answers success.

What the app may send: the raw Google Play install-referrer string in `referrer` (this module reads the values out of it) and / or the
explicit fields platform, campaign_id, adset_id, ad_id, click_id, utm_*.

THE AD LINK CONVENTION (so the ids arrive; put these values, percent-encoded, in the Play Store link's `referrer=` parameter):
  Meta    utm_source=facebook&utm_medium=paid&utm_campaign={{campaign.id}}&utm_term={{adset.id}}&utm_content={{ad.id}}
  Google  utm_source=google&utm_medium=cpc&utm_campaign={campaignid}&utm_term={adgroupid}&utm_content={creative}&gclid={gclid}
so utm_campaign = campaign id, utm_term = ad set / ad group id, utm_content = ad id.

An iPhone gives the app no install referrer, so iPhone installs are not attributed here (use App Store campaign links: pt= / ct=).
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
from utils.timezone import ist_today

router = APIRouter(prefix="/attribution", tags=["attribution"])
logger = logging.getLogger(__name__)

PLATFORMS = ("meta", "google", "other", "organic")
# utm_source -> the ad platform
_SOURCE_PLATFORM = {
    "facebook": "meta", "fb": "meta", "instagram": "meta", "ig": "meta", "meta": "meta", "meta_ads": "meta",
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
        "campaign_id": pick(data.campaign_id, "campaign_id", "campaignid", "utm_campaign"),
        "adset_id": pick(data.adset_id, "adset_id", "adgroupid", "ad_group_id", "utm_term"),
        "ad_id": pick(data.ad_id, "ad_id", "creative", "utm_content"),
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


# ── report ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _day(value: Optional[str], name: str) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} must be a date like 2026-12-31")


def _report_rows(group_by: str, platform: Optional[str], day_from: Optional[date], day_to: Optional[date]) -> List[dict]:
    columns = GROUPS[group_by]
    where, params = [], {}
    if day_from:
        where.append("a.created_at >= %(day_from)s")
        params["day_from"] = datetime.combine(day_from, datetime.min.time())
    if day_to:
        where.append("a.created_at < %(day_to)s")
        params["day_to"] = datetime.combine(day_to + timedelta(days=1), datetime.min.time())
    if platform:
        where.append("a.platform = %(platform)s")
        params["platform"] = platform
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    outer = "".join(f", a.{c}" for c in columns)
    sql = (
        "SELECT a.platform" + outer + ","
        " COUNT(*) AS companies,"
        " COUNT(CASE WHEN u.status = 1 THEN u.user_id END) AS active"
        " FROM install_attribution a JOIN users u ON u.user_id = a.user_id" + where_sql +
        " GROUP BY a.platform" + outer +
        " ORDER BY companies DESC, a.platform"
    )
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute(sql, params)
        return [dict(r) for r in cursor.fetchall()]
    finally:
        cursor.close()
        return_connection(conn)


@router.get("/reports/ad-attribution", dependencies=[Depends(require_operator)])
async def ad_attribution_report(
    group_by: str = Query("campaign", description="platform | campaign | adset | ad"),
    platform: Optional[str] = Query(None, description="meta | google | other | organic"),
    date_from: Optional[str] = Query(None, alias="from", description="first day, YYYY-MM-DD"),
    date_to: Optional[str] = Query(None, alias="to", description="last day, YYYY-MM-DD (included)"),
):
    """
    Companies that registered, per ad platform and (group_by) campaign / ad set or ad group / ad. Each company is counted once.
    `active` = of those, still active. `totals` is the same count per platform ('organic' = no ad). Registrations, not raw installs.
    """
    if group_by not in GROUPS:
        raise HTTPException(status_code=400, detail="group_by must be platform, campaign, adset or ad")
    if platform is not None and platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="platform must be meta, google, other or organic")
    day_from, day_to = _day(date_from, "from"), _day(date_to, "to")
    if day_from and day_to and day_to < day_from:
        raise HTTPException(status_code=400, detail="to must not be before from")
    try:
        rows = _report_rows(group_by, platform, day_from, day_to)
    except Exception as exc:
        logger.error("[Attribution] report failed: %s", exc)
        raise HTTPException(status_code=500, detail="The report could not be built")
    totals: Dict[str, int] = {}
    for row in rows:
        totals[row["platform"]] = totals.get(row["platform"], 0) + int(row["companies"])
    return {"success": True, "group_by": group_by, "data": rows, "totals": totals}


# ── the per-day report (Console > Growth) ────────────────────────────────────────────────────────────────────────────────
MAX_DAYS = 366
DEFAULT_DAYS = 30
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
    day_to = _day(date_to, "to") or ist_today()
    day_from = _day(date_from, "from") or (day_to - timedelta(days=DEFAULT_DAYS - 1))
    if day_to < day_from:
        raise HTTPException(status_code=400, detail="to must not be before from")
    if (day_to - day_from).days + 1 > MAX_DAYS:
        raise HTTPException(status_code=400, detail=f"The range can be at most {MAX_DAYS} days")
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
