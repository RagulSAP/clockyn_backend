import logging
import os
import re
import uuid
from typing import Optional

from fastapi import HTTPException
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel

from core_functions.db_function import get_db_connection, return_connection

logger = logging.getLogger(__name__)

# Every guide video lives under this prefix: the admin routes only register / delete keys below it, so they can never
# be used to presign or delete another object of the bucket (face photos, invoices, chat files ...).
GUIDE_VIDEO_PREFIX = "guide_videos/"
GUIDE_THUMB_PREFIX = GUIDE_VIDEO_PREFIX + "thumbs/"        # poster images: still below GUIDE_VIDEO_PREFIX
THUMB_CONTENT_TYPES = ("image/jpeg", "image/png", "image/webp")
UPLOAD_KINDS = ("video", "thumbnail")
MAX_VIDEO_NAME = 150
MAX_DESCRIPTION = 300
MAX_DURATION_SECONDS = 86400
DEFAULT_VIEW_LIMIT = 1000
MAX_VIEW_LIMIT = 5000


class VideoUploadUrlRequest(BaseModel):
    filename: str
    content_type: str
    kind: Optional[str] = "video"          # 'video' (default) or 'thumbnail'


class VideoCreateRequest(BaseModel):
    video_name: str
    s3_path: str
    duration_seconds: Optional[int] = None
    thumbnail_path: Optional[str] = None
    description: Optional[str] = None


class VideoUpdateRequest(BaseModel):
    """Only the fields that are SENT change. description '' / null and thumbnail_path null / '' clear the value;
    duration_seconds null clears it too."""
    video_name: Optional[str] = None
    status: Optional[int] = None
    duration_seconds: Optional[int] = None
    thumbnail_path: Optional[str] = None
    description: Optional[str] = None


class VideoViewRequest(BaseModel):
    user_id: str
    org_id: str


# ---------------------------------------------------------------------------------------------- pure helpers
def normalize_s3_key(s3_path: Optional[str], bucket: Optional[str] = None) -> Optional[str]:
    """`support_video.s3_path` may be a bare key (`guide_videos/a.mp4`) or an `s3://bucket/key` URI: returns the key."""
    path = (s3_path or "").strip()
    if path.startswith("s3://"):
        path = path[len("s3://"):]
        head, _, rest = path.partition("/")
        path = rest if (bucket is None or head == bucket) else path
    path = path.lstrip("/")
    return path or None


def safe_filename(filename: Optional[str]) -> str:
    """A file name that is safe inside an S3 key: no directories, only [A-Za-z0-9._-], extension kept."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:60] or "video"
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:8].lower()
    return f"{stem}.{ext}" if ext else stem


def new_video_key(filename: Optional[str]) -> str:
    return f"{GUIDE_VIDEO_PREFIX}{uuid.uuid4().hex}_{safe_filename(filename)}"


def new_thumb_key(filename: Optional[str]) -> str:
    stem = safe_filename(filename)
    if stem == "video":                                   # safe_filename's default for an empty name
        stem = "thumbnail"
    return f"{GUIDE_THUMB_PREFIX}{uuid.uuid4().hex}_{stem}"


def is_guide_video_key(key: Optional[str]) -> bool:
    return bool(key) and key.startswith(GUIDE_VIDEO_PREFIX) and ".." not in key and len(key) > len(GUIDE_VIDEO_PREFIX)


def is_guide_thumb_key(key: Optional[str]) -> bool:
    return is_guide_video_key(key) and key.startswith(GUIDE_THUMB_PREFIX) and len(key) > len(GUIDE_THUMB_PREFIX)


def clean_duration(value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_DURATION_SECONDS:
        raise HTTPException(status_code=400, detail=f"duration_seconds must be a whole number between 0 and {MAX_DURATION_SECONDS}")
    return value


def clean_description(text: Optional[str]) -> Optional[str]:
    cleaned = (text or "").strip()
    if len(cleaned) > MAX_DESCRIPTION:
        raise HTTPException(status_code=400, detail=f"Description must be at most {MAX_DESCRIPTION} characters")
    return cleaned or None


def clean_thumbnail_path(path: Optional[str]) -> Optional[str]:
    key = normalize_s3_key(path, _bucket())
    if key is None:
        return None
    if not is_guide_thumb_key(key) or len(key) > 300:
        raise HTTPException(status_code=400, detail=f"thumbnail_path must be below {GUIDE_THUMB_PREFIX}")
    return key


def clean_video_name(name: Optional[str]) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Video name is required")
    if len(cleaned) > MAX_VIDEO_NAME:
        raise HTTPException(status_code=400, detail=f"Video name must be at most {MAX_VIDEO_NAME} characters")
    return cleaned


def _bucket() -> Optional[str]:
    from ml.s3 import S3_BUCKET
    return S3_BUCKET


def _thumbnail_url(key: Optional[str], video_id) -> Optional[str]:
    """Presigned GET URL of the poster image; a failure only loses the thumbnail, never the video."""
    if not key:
        return None
    from ml.s3 import get_support_video_url
    try:
        return get_support_video_url(key)
    except Exception:
        logger.exception("Could not presign the thumbnail of guide video %s", video_id)
        return None


def _delete_thumbnail(key: Optional[str], video_id) -> None:
    """Best effort: a failure is logged and never fails the request. Only keys below guide_videos/thumbs/ are ever deleted."""
    if not is_guide_thumb_key(key):
        return
    from ml.s3 import delete_s3_object
    try:
        delete_s3_object(key)
    except Exception:
        logger.exception("Guide video %s: its thumbnail %s could not be removed from S3", video_id, key)


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


# ---------------------------------------------------------------------------------------------- app (Video Hub)
async def get_active_support_videos():
    """Active (status = 1) guide videos, oldest first, each with a presigned playback URL, its duration / description (or null)
    and a presigned thumbnail URL (null when it has none or the presign fails)."""
    from ml.s3 import get_support_video_url
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, video_name, s3_path, duration_seconds, thumbnail_path, description, created_at "
                "FROM support_video WHERE status = 1 ORDER BY id"
            )
            rows = cur.fetchall()
    finally:
        return_connection(conn)

    videos = []
    for row in rows:
        key = normalize_s3_key(row["s3_path"], _bucket())
        try:
            url = get_support_video_url(key)
        except Exception:
            logger.exception("Could not presign guide video %s", row["id"])
            continue
        if url:
            videos.append({
                "id": row["id"], "name": row["video_name"], "url": url,
                "duration_seconds": row.get("duration_seconds"),
                "thumbnail_url": _thumbnail_url(row.get("thumbnail_path"), row["id"]),
                "description": row.get("description"),
                "created_at": _iso(row.get("created_at")),
            })
    return videos


async def record_video_view(video_id: int, user_id: str, org_id: str):
    """The app opened an ACTIVE guide video: one row per tap (who / which organisation / which video)."""
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, video_name FROM support_video WHERE id = %s AND status = 1", (video_id,))
            video = cur.fetchone()
            if not video:
                raise HTTPException(status_code=404, detail="Video not found")
            cur.execute(
                "INSERT INTO support_video_view (video_id, video_name, user_id, org_id) VALUES (%s, %s, %s, %s)",
                (video["id"], video["video_name"], user_id, org_id),
            )
        conn.commit()
        return {"success": True}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        logger.exception("Could not record video view")
        raise HTTPException(status_code=500, detail="Could not record the view")
    finally:
        return_connection(conn)


# ---------------------------------------------------------------------------------------------- operator (admin web app)
async def list_all_support_videos():
    """Every guide video, any status, with its view count and a preview link."""
    from ml.s3 import get_support_video_url
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT s.id, s.video_name, s.s3_path, s.status, s.created_at, s.duration_seconds, s.thumbnail_path, s.description,
                       COUNT(v.id) AS view_count
                FROM support_video s
                LEFT JOIN support_video_view v ON v.video_id = s.id
                GROUP BY s.id
                ORDER BY s.id
                """
            )
            rows = [dict(r) for r in cur.fetchall()]
    finally:
        return_connection(conn)
    for row in rows:
        try:
            row["url"] = get_support_video_url(normalize_s3_key(row["s3_path"], _bucket()))
        except Exception:
            logger.exception("Could not presign guide video %s", row["id"])
            row["url"] = None
        row["thumbnail_url"] = _thumbnail_url(row.get("thumbnail_path"), row["id"])
    return rows


async def create_video_upload_url(data: VideoUploadUrlRequest):
    """Step 1 of an upload: a presigned PUT URL and the key the file will have."""
    from ml.s3 import create_support_video_upload_url
    kind = (data.kind or "video").strip().lower()
    if kind not in UPLOAD_KINDS:
        raise HTTPException(status_code=400, detail="kind must be 'video' or 'thumbnail'")
    content_type = (data.content_type or "").strip().lower()
    if kind == "thumbnail":
        if content_type not in THUMB_CONTENT_TYPES:
            raise HTTPException(status_code=400, detail="A thumbnail must be a JPEG, PNG or WebP image")
        key = new_thumb_key(data.filename)
    else:
        if not content_type.startswith("video/"):
            raise HTTPException(status_code=400, detail="Only video files can be uploaded")
        key = new_video_key(data.filename)
    try:
        url = create_support_video_upload_url(key, content_type)
    except Exception:
        logger.exception("Could not presign a guide video upload")
        raise HTTPException(status_code=500, detail="Could not prepare the upload")
    return {"success": True, "upload_url": url, "s3_path": key, "content_type": content_type, "kind": kind}


async def create_support_video(data: VideoCreateRequest):
    """Step 2 of an upload: register the uploaded file (active)."""
    name = clean_video_name(data.video_name)
    key = normalize_s3_key(data.s3_path, _bucket())
    if not is_guide_video_key(key):
        raise HTTPException(status_code=400, detail=f"s3_path must be below {GUIDE_VIDEO_PREFIX}")
    duration = clean_duration(data.duration_seconds)
    thumbnail = clean_thumbnail_path(data.thumbnail_path)
    description = clean_description(data.description)
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO support_video (video_name, s3_path, status, duration_seconds, thumbnail_path, description) "
                "VALUES (%s, %s, 1, %s, %s, %s) "
                "RETURNING id, video_name, s3_path, status, created_at, duration_seconds, thumbnail_path, description",
                (name, key, duration, thumbnail, description),
            )
            video = dict(cur.fetchone())
        conn.commit()
        video["thumbnail_url"] = _thumbnail_url(video.get("thumbnail_path"), video["id"])
        return {"success": True, "video": video}
    except Exception:
        conn.rollback()
        logger.exception("Could not register the guide video")
        raise HTTPException(status_code=500, detail="Could not save the video")
    finally:
        return_connection(conn)


async def update_support_video(video_id: int, data: VideoUpdateRequest):
    """Rename, switch the status (1 = shown in the app, 0 = hidden) and / or edit duration, thumbnail and description.
    Only the fields present in the request change (null / '' clears description and thumbnail_path, null clears the duration)."""
    sent = getattr(data, "model_fields_set", None)
    if sent is None:
        sent = data.__fields_set__
    sets, params = [], []
    if data.video_name is not None:
        sets.append("video_name = %s")
        params.append(clean_video_name(data.video_name))
    if data.status is not None:
        if data.status not in (0, 1):
            raise HTTPException(status_code=400, detail="status must be 0 or 1")
        sets.append("status = %s")
        params.append(data.status)
    if "duration_seconds" in sent:
        sets.append("duration_seconds = %s")
        params.append(clean_duration(data.duration_seconds))
    if "description" in sent:
        sets.append("description = %s")
        params.append(clean_description(data.description))
    thumb_sent = "thumbnail_path" in sent
    new_thumb = None
    if thumb_sent:
        new_thumb = clean_thumbnail_path(data.thumbnail_path)
        sets.append("thumbnail_path = %s")
        params.append(new_thumb)
    if not sets:
        raise HTTPException(status_code=400, detail="Nothing to update")
    old_thumb = None
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if thumb_sent:                                  # the file that this update replaces (row locked until commit)
                cur.execute("SELECT thumbnail_path FROM support_video WHERE id = %s FOR UPDATE", (video_id,))
                current = cur.fetchone()
                if not current:
                    raise HTTPException(status_code=404, detail="Video not found")
                old_thumb = current["thumbnail_path"]
            cur.execute(f"UPDATE support_video SET {', '.join(sets)} WHERE id = %s", (*params, video_id))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Video not found")
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        logger.exception("Could not update the guide video")
        raise HTTPException(status_code=500, detail="Could not update the video")
    finally:
        return_connection(conn)

    if thumb_sent and old_thumb and old_thumb != new_thumb:
        _delete_thumbnail(old_thumb, video_id)
    return {"success": True}


async def delete_support_video(video_id: int):
    """Delete the row and (best effort) the file. The view history stays: it keeps the video name."""
    from ml.s3 import delete_s3_object
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("DELETE FROM support_video WHERE id = %s RETURNING s3_path, thumbnail_path", (video_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Video not found")
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        logger.exception("Could not delete the guide video")
        raise HTTPException(status_code=500, detail="Could not delete the video")
    finally:
        return_connection(conn)

    key = normalize_s3_key(row["s3_path"], _bucket())
    if is_guide_video_key(key):
        try:
            delete_s3_object(key)
        except Exception:
            logger.exception("Guide video row %s deleted but its file %s could not be removed from S3", video_id, key)
    _delete_thumbnail(row.get("thumbnail_path"), video_id)
    return {"success": True}


async def list_support_video_views(video_id: Optional[int] = None, limit: int = DEFAULT_VIEW_LIMIT):
    """Newest first: which user of which organisation opened which video (names joined at read time)."""
    limit = max(1, min(int(limit or DEFAULT_VIEW_LIMIT), MAX_VIEW_LIMIT))
    where, params = "", []
    if video_id is not None:
        where = "WHERE v.video_id = %s"
        params.append(video_id)
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT v.id, v.video_id, v.video_name, v.user_id, v.org_id, v.viewed_at,
                       u.name AS user_name, u.email AS user_email, u.mobile_number AS user_mobile, u.role_id,
                       o.org_name
                FROM support_video_view v
                LEFT JOIN users u ON u.user_id = v.user_id
                LEFT JOIN org_info o ON o.org_id = v.org_id
                {where}
                ORDER BY v.viewed_at DESC, v.id DESC
                LIMIT %s
                """,
                (*params, limit),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        return_connection(conn)
