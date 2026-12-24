"""Console > App versions: the release history of the mobile app and the policy the in-app "update available" modal follows.

  GET   /app-versions         any operator   the current release per platform, the history (newest first, 200 rows) and the store links
  POST  /app-versions         role_id 1      add a release for Android and/or iPhone (the old active row becomes status 0)
  PATCH /app-versions/{id}    role_id 1      change min_supported / force_update / message of the current row

The app id comes from the server setting APP_ID and the store links from ANDROID_STORE_URL / IOS_STORE_URL: the Console does not edit
them and the table has no store_url column. Rules live in core_functions/app_version_functions.py; this file only does the HTTP side.
"""
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from psycopg2.extras import RealDictCursor

from core_functions import app_version_functions as avf
from core_functions.db_function import get_db_connection, return_connection
from core_functions.operator_auth import operator_id, require_operator, require_operator_super
from core_functions.version_function import store_url_for
from utils import branding

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/app-versions", tags=["app-versions"])


class NewAppVersion(BaseModel):
    platforms: List[str]
    version: str
    min_supported: Optional[str] = None
    force_update: bool = False
    message: Optional[str] = None
    allow_lower: bool = False


class AppVersionChange(BaseModel):
    min_supported: Optional[str] = None
    force_update: Optional[bool] = None
    message: Optional[str] = None


def _http(exc: avf.AppVersionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("", dependencies=[Depends(require_operator)])
async def list_app_versions():
    app_id = branding.app_id()
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        data = avf.list_versions(cursor, app_id)
        return {"success": True, "app_id": app_id, **data,
                "store_urls": {"android": store_url_for("android"), "ios": store_url_for("ios")}}
    except Exception:
        logger.exception("[AppVersions] list failed")
        raise HTTPException(status_code=500, detail="The versions could not be loaded")
    finally:
        cursor.close()
        return_connection(conn)


@router.post("", dependencies=[Depends(require_operator_super)])
async def add_app_version(body: NewAppVersion, request: Request):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        created = avf.add_versions(cursor, branding.app_id(), body.platforms, body.version, body.min_supported, body.force_update,
                                   body.message, body.allow_lower, _operator_email(request))
        conn.commit()
        return {"success": True, "created": created}
    except avf.AppVersionError as exc:
        conn.rollback()
        raise _http(exc)
    except Exception:
        conn.rollback()
        logger.exception("[AppVersions] add failed")
        raise HTTPException(status_code=500, detail="The version could not be saved")
    finally:
        cursor.close()
        return_connection(conn)


@router.patch("/{version_id}", dependencies=[Depends(require_operator_super)])
async def change_app_version(version_id: int, body: AppVersionChange):
    changes = body.model_dump(exclude_unset=True)
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        row = avf.edit_version(cursor, version_id, changes)
        conn.commit()
        return {"success": True, "row": row}
    except avf.AppVersionError as exc:
        conn.rollback()
        raise _http(exc)
    except Exception:
        conn.rollback()
        logger.exception("[AppVersions] edit failed")
        raise HTTPException(status_code=500, detail="The version could not be saved")
    finally:
        cursor.close()
        return_connection(conn)


def _operator_email(request: Request) -> Optional[str]:
    who = operator_id(request)
    return who.strip().lower()[:255] if isinstance(who, str) and who.strip() else None
