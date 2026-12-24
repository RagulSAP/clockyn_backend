"""Release history of the mobile app (table `app_version_control`), used by Console > App versions (router/app_versions.py).

The table keeps one row per release and platform. Exactly one row per (app_id, platform) is ACTIVE (status = 1): the policy that
GET /version/check compares the installed app with (core_functions/version_function.py). Adding a release makes the old active row
status 0 and inserts the new one, so nothing is ever deleted and the history stays. The store link and the app id are NOT stored
here: they are server settings (ANDROID_STORE_URL / IOS_STORE_URL, APP_ID).

Every function raises AppVersionError(status_code, detail) for a rule the caller broke (the router turns it into the HTTP answer) and
never commits: the router commits once after all rows are written, so a failure leaves nothing half saved.
"""
import re
from typing import Dict, List, Optional

from core_functions.version_function import compare_versions, parse_version

PLATFORMS = ("android", "ios")
MESSAGE_MAX = 500
HISTORY_LIMIT = 200
DEFAULT_MIN_SUPPORTED = "1.0.0"
_STRICT_VERSION = re.compile(r"^\d{1,6}(?:\.\d{1,6}){0,3}$")      # 1 / 1.0 / 1.0.3 / 1.0.3.1, at most 20 characters in all

_COLUMNS = "id, app_id, platform, latest_version, min_supported, force_update, message, status, created_by, updated_at"


class AppVersionError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def clean_version(value, field: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > 20 or not _STRICT_VERSION.match(text):
        raise AppVersionError(400, f"{field} must be a number like {'1.0.3' if field == 'version' else '1.0.0'}")
    return text


def clean_message(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) > MESSAGE_MAX:
        raise AppVersionError(400, f"message is too long ({MESSAGE_MAX} characters at most)")
    return text or None


def clean_platforms(values) -> List[str]:
    if not isinstance(values, list) or not values or any(not isinstance(v, str) for v in values):
        raise AppVersionError(400, "platforms must be android and/or ios")
    wanted = {v.strip().lower() for v in values}
    if not wanted <= set(PLATFORMS):
        raise AppVersionError(400, "platforms must be android and/or ios")
    return [p for p in PLATFORMS if p in wanted]


def row_out(row: Dict) -> Dict:
    updated = row.get("updated_at")
    return {
        "id": row["id"], "app_id": row["app_id"], "platform": row["platform"],
        "latest_version": row["latest_version"], "min_supported": row["min_supported"],
        "force_update": bool(row["force_update"]), "message": row["message"], "status": int(row["status"]),
        "created_by": row.get("created_by"),
        "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else updated,
    }


def list_versions(cursor, app_id: str) -> Dict:
    """{"current": {"android": Row | None, "ios": Row | None}, "history": [Row, ...]} (history: newest first, both platforms)."""
    cursor.execute(f"SELECT {_COLUMNS} FROM app_version_control WHERE app_id = %s AND status = 1", (app_id,))
    active = {r["platform"]: row_out(r) for r in cursor.fetchall()}
    cursor.execute(f"SELECT {_COLUMNS} FROM app_version_control WHERE app_id = %s ORDER BY id DESC LIMIT {HISTORY_LIMIT}", (app_id,))
    return {"current": {p: active.get(p) for p in PLATFORMS}, "history": [row_out(r) for r in cursor.fetchall()]}


def add_versions(cursor, app_id: str, platforms, version, min_supported, force_update: bool, message, allow_lower: bool,
                 operator: Optional[str]) -> List[Dict]:
    """Make `version` the active release of every platform in `platforms`. All rules are checked for every platform before the
    first write. min_supported None keeps the platform's current minimum (1.0.0 when it has none)."""
    wanted = clean_platforms(platforms)
    latest = clean_version(version, "version")
    explicit_min = clean_version(min_supported, "min_supported") if min_supported not in (None, "") else None
    text = clean_message(message)
    if explicit_min and compare_versions(parse_version(explicit_min), parse_version(latest)) > 0:
        raise AppVersionError(400, "min_supported must not be higher than the version")

    plan = []
    for platform in wanted:
        cursor.execute("SELECT id, latest_version, min_supported FROM app_version_control "
                       "WHERE app_id = %s AND platform = %s AND status = 1 FOR UPDATE", (app_id, platform))
        current = cursor.fetchone()
        if current:
            order = compare_versions(parse_version(latest), parse_version(current["latest_version"]))
            if order == 0:
                raise AppVersionError(409, f"version {latest} is already the current version for {platform}")
            if order < 0 and not allow_lower:
                raise AppVersionError(400, f"version {latest} is lower than the current {current['latest_version']} for {platform}; "
                                           "tick allow_lower to roll back")
        minimum = explicit_min or (current["min_supported"] if current else DEFAULT_MIN_SUPPORTED)
        if compare_versions(parse_version(minimum), parse_version(latest)) > 0:
            raise AppVersionError(400, "min_supported must not be higher than the version")
        plan.append((platform, current, minimum))

    created = []
    for platform, current, minimum in plan:
        if current:
            cursor.execute("UPDATE app_version_control SET status = 0, updated_at = now() WHERE id = %s", (current["id"],))
        cursor.execute(
            "INSERT INTO app_version_control (app_id, platform, latest_version, min_supported, force_update, message, status, created_by) "
            f"VALUES (%s, %s, %s, %s, %s, %s, 1, %s) RETURNING {_COLUMNS}",
            (app_id, platform, latest, minimum, bool(force_update), text, (operator or None)))
        created.append(row_out(cursor.fetchone()))
    return created


def edit_version(cursor, version_id: int, changes: Dict) -> Dict:
    """Change min_supported / force_update / message of the ACTIVE row `version_id`. `changes` holds only the fields the caller sent."""
    if not changes:
        raise AppVersionError(400, "nothing to change: send min_supported, force_update or message")
    cursor.execute(f"SELECT {_COLUMNS} FROM app_version_control WHERE id = %s FOR UPDATE", (version_id,))
    row = cursor.fetchone()
    if not row:
        raise AppVersionError(404, "Version not found")
    if int(row["status"]) != 1:
        raise AppVersionError(409, "Only the current version can be edited")
    minimum = clean_version(changes["min_supported"], "min_supported") if "min_supported" in changes else row["min_supported"]
    if compare_versions(parse_version(minimum), parse_version(row["latest_version"])) > 0:
        raise AppVersionError(400, "min_supported must not be higher than the version")
    if "force_update" in changes and not isinstance(changes["force_update"], bool):
        raise AppVersionError(400, "force_update must be true or false")
    force = changes["force_update"] if "force_update" in changes else bool(row["force_update"])
    text = clean_message(changes["message"]) if "message" in changes else row["message"]
    cursor.execute(f"UPDATE app_version_control SET min_supported = %s, force_update = %s, message = %s, updated_at = now() "
                   f"WHERE id = %s RETURNING {_COLUMNS}", (minimum, force, text, version_id))
    return row_out(cursor.fetchone())
