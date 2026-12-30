"""Meta Conversions API: the app tells the server which install a logged-in user is.

  POST /attribution/meta-identity   the app calls it after login / registration with the install id (anon_id) and a few device facts.
                                    One row per user (upsert). The server needs them to send the paid-plan Purchase to Meta
                                    (services/meta_capi.py): user_data.anon_id + app_data.extinfo.

Authenticated as the logged-in user (the Bearer token decides WHOSE identity is saved; the body carries no user id). It always answers
{"success": true} quickly and never leaks an error: a failure is only logged. The app is not blocked by it.
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field, field_validator
from typing import Literal

from core_functions.auth_dependency import require_identity
from core_functions.auth_policy import Identity
from core_functions.db_function import get_db_connection, return_connection

router = APIRouter(prefix="/attribution", tags=["attribution"])
logger = logging.getLogger(__name__)

# column limits of meta_identity (longer values are cut, not refused)
LIMITS = {
    "app_version": 50, "os_version": 50, "device_model": 100, "locale": 20, "timezone": 64,
    "timezone_abbr": 20, "carrier": 50, "screen_width": 10, "screen_height": 10,
    "screen_density": 10, "cpu_cores": 5, "storage_total": 10, "storage_free": 10, "madid": 64,
}


class MetaIdentity(BaseModel):
    anon_id:          str = Field(..., min_length=1, max_length=64)
    platform:         Literal["ios", "android"]
    app_version:      Optional[str] = Field(None, max_length=200)
    os_version:       Optional[str] = Field(None, max_length=200)
    device_model:     Optional[str] = Field(None, max_length=200)
    locale:           Optional[str] = Field(None, max_length=200)
    timezone:         Optional[str] = Field(None, max_length=200)
    tracking_enabled: bool = False
    madid:            Optional[str] = Field(None, max_length=64)    # Android ad id / iOS IDFA; never hashed; None when not permitted
    timezone_abbr:    Optional[str] = Field(None, max_length=50)    # extinfo[7]: abbreviated tz, e.g. "IST"
    carrier:          Optional[str] = Field(None, max_length=100)   # extinfo[8]: carrier name
    screen_width:     Optional[str] = Field(None, max_length=10)    # extinfo[9]: pixels
    screen_height:    Optional[str] = Field(None, max_length=10)    # extinfo[10]: pixels
    screen_density:   Optional[str] = Field(None, max_length=10)    # extinfo[11]: DPI
    cpu_cores:        Optional[str] = Field(None, max_length=5)     # extinfo[12]
    storage_total:    Optional[str] = Field(None, max_length=10)    # extinfo[13]: external storage GB
    storage_free:     Optional[str] = Field(None, max_length=10)    # extinfo[14]: free external storage GB

    @field_validator("anon_id")
    @classmethod
    def _anon_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("anon_id must not be blank")
        return value


def _cut(value: Optional[str], name: str) -> Optional[str]:
    text = (value or "").strip()
    return text[:LIMITS[name]] if text else None


@router.post("/meta-identity")
def save_meta_identity(data: MetaIdentity, identity: Identity = Depends(require_identity)):
    """Save (or replace) the install identity of the logged-in user. Always {"success": true}."""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            """
            INSERT INTO meta_identity (user_id, anon_id, platform, app_version, os_version, device_model, locale, timezone,
                                       tracking_enabled, madid, timezone_abbr, carrier,
                                       screen_width, screen_height, screen_density, cpu_cores, storage_total, storage_free)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                anon_id = EXCLUDED.anon_id, platform = EXCLUDED.platform, app_version = EXCLUDED.app_version,
                os_version = EXCLUDED.os_version, device_model = EXCLUDED.device_model, locale = EXCLUDED.locale,
                timezone = EXCLUDED.timezone, tracking_enabled = EXCLUDED.tracking_enabled,
                madid = EXCLUDED.madid, timezone_abbr = EXCLUDED.timezone_abbr, carrier = EXCLUDED.carrier,
                screen_width = EXCLUDED.screen_width, screen_height = EXCLUDED.screen_height,
                screen_density = EXCLUDED.screen_density, cpu_cores = EXCLUDED.cpu_cores,
                storage_total = EXCLUDED.storage_total, storage_free = EXCLUDED.storage_free,
                updated_at = now()
            """,
            (identity.user_id, data.anon_id, data.platform,
             _cut(data.app_version, "app_version"), _cut(data.os_version, "os_version"),
             _cut(data.device_model, "device_model"), _cut(data.locale, "locale"), _cut(data.timezone, "timezone"),
             data.tracking_enabled,
             _cut(data.madid, "madid"), _cut(data.timezone_abbr, "timezone_abbr"), _cut(data.carrier, "carrier"),
             _cut(data.screen_width, "screen_width"), _cut(data.screen_height, "screen_height"),
             _cut(data.screen_density, "screen_density"), _cut(data.cpu_cores, "cpu_cores"),
             _cut(data.storage_total, "storage_total"), _cut(data.storage_free, "storage_free")),
        )
        conn.commit()
        # After commit: trigger any milestone rows waiting for this user's identity (background, never blocks).
        # Skipped under pytest: the trigger thread would call the real DB, not the monkeypatched one.
        import sys as _sys
        if "pytest" not in _sys.modules:
            try:
                import threading as _threading
                from services import meta_capi as _capi
                _threading.Thread(
                    target=_capi.trigger_pending_identity_for_user,
                    args=(identity.user_id,),
                    name="meta-id-trigger",
                    daemon=True,
                ).start()
            except Exception:
                logger.warning("meta-identity: could not trigger pending_identity for user %s", identity.user_id)
    except Exception:
        logger.exception("meta-identity: could not save the identity of a user")
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            return_connection(conn)
    return {"success": True}
