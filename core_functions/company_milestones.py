"""Once-per-company milestones the mobile app reports to Meta as app events (CompanyActivated, FirstPunchIn).

The app fires such an event only when the server says "this call was the first": `POST /add-staff` answers `company_activated: true` and
the face punch-in answers `first_punch_in: true` exactly once per company. The flag lives in the table `company_milestone` (migration 048),
primary key (org_id, milestone), so a reinstall, a re-login, a duplicate or concurrent call, or a delete + re-add of staff can never produce
a second "first": `claim` is an `INSERT ... ON CONFLICT DO NOTHING` and only the call that inserted the row gets True.

Everything here is best-effort: a failure is logged and the safe answer (False / None) is returned, so it never breaks staff creation or a punch.
No personal data is stored (an organisation id, a milestone name and a timestamp).
"""
import logging
import os

logger = logging.getLogger(__name__)

COMPANY_CREATED = "company_created"
COMPANY_ACTIVATED = "company_activated"
FIRST_PUNCH_IN = "first_punch_in"
MILESTONES = (COMPANY_CREATED, COMPANY_ACTIVATED, FIRST_PUNCH_IN)


def _schedule_capi(org_id: str, milestone: str) -> None:
    """Fire-and-forget Meta CAPI send after a milestone is claimed. Never raises."""
    try:
        from services import meta_capi
        meta_capi.schedule_milestone(org_id, milestone)
    except Exception:
        logger.exception("company milestone: could not schedule CAPI send for %s/%s", org_id, milestone)

_DEFAULT_ACTIVATION_STAFF_THRESHOLD = 3


def _threshold_from_env() -> int:
    """ACTIVATION_STAFF_THRESHOLD from the environment (optional): a positive whole number; anything else falls back to 3."""
    raw = os.getenv("ACTIVATION_STAFF_THRESHOLD")
    if raw is None or not str(raw).strip():
        return _DEFAULT_ACTIVATION_STAFF_THRESHOLD
    try:
        value = int(str(raw).strip())
    except ValueError:
        logger.warning("ACTIVATION_STAFF_THRESHOLD=%r is not a whole number; using %d", raw, _DEFAULT_ACTIVATION_STAFF_THRESHOLD)
        return _DEFAULT_ACTIVATION_STAFF_THRESHOLD
    if value <= 0:
        logger.warning("ACTIVATION_STAFF_THRESHOLD=%r must be positive; using %d", raw, _DEFAULT_ACTIVATION_STAFF_THRESHOLD)
        return _DEFAULT_ACTIVATION_STAFF_THRESHOLD
    return value


# A company is "activated" when its ACTIVE staff count (managers and staff) first reaches this number. Change it here or set the environment
# variable ACTIVATION_STAFF_THRESHOLD (default 3); it is read once at import.
ACTIVATION_STAFF_THRESHOLD = _threshold_from_env()


def count_active_staff(cursor, org_id: str) -> int:
    """Active managers and staff of the organisation (roles 2 and 3, status 1), including those whose parent_id is a manager of the
    organisation (created by the old code path; migration 034 gives them a manager_id). The one definition used by the plan's staff limit
    (add_staff_function.assert_staff_capacity) and by the activation milestone. Raises on a database error."""
    cursor.execute(
        """SELECT COUNT(*) AS cnt FROM users
           WHERE role_id IN (2,3) AND status = 1
           AND (parent_id = %s OR manager_id IN (SELECT m.user_id FROM users m WHERE m.parent_id = %s AND m.role_id = 2))""",
        (org_id, org_id)
    )
    return int(cursor.fetchone()['cnt'] or 0)


def claim(cursor, org_id: str, milestone: str) -> bool:
    """True only for the call that recorded the milestone for this company; every later call (any connection, any instance) gets False.
    The caller commits. Raises on a database error (the callers below wrap it)."""
    cursor.execute(
        "INSERT INTO company_milestone (org_id, milestone) VALUES (%s, %s) ON CONFLICT (org_id, milestone) DO NOTHING",
        (org_id, milestone),
    )
    return cursor.rowcount == 1


def record_staff_added(conn, cursor, org_id: str):
    """After the staff row is committed: (staff_count, company_activated). staff_count is the active staff count including the new member
    (None when it could not be counted); company_activated is True only on the call that first reaches ACTIVATION_STAFF_THRESHOLD and
    recorded the flag. Never raises; its own commit / rollback, so it cannot undo the staff row."""
    staff_count = None
    try:
        staff_count = count_active_staff(cursor, org_id)
        activated = False
        if staff_count >= ACTIVATION_STAFF_THRESHOLD:
            activated = claim(cursor, org_id, COMPANY_ACTIVATED)
        conn.commit()
        if activated:
            _schedule_capi(org_id, COMPANY_ACTIVATED)
        return staff_count, activated
    except Exception:
        logger.exception("company milestone (company_activated) failed; staff creation is unaffected")
        try:
            conn.rollback()
        except Exception:
            pass
        return staff_count, False


def record_punch_in(conn, cursor, org_id: str) -> bool:
    """After the punch-in row is committed: True only for the first punch-in ever recorded for the company. Never raises; own commit."""
    try:
        first = claim(cursor, org_id, FIRST_PUNCH_IN)
        conn.commit()
        if first:
            _schedule_capi(org_id, FIRST_PUNCH_IN)
        return first
    except Exception:
        logger.exception("company milestone (first_punch_in) failed; the punch is unaffected")
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def record_company_created(conn, cursor, org_id: str) -> bool:
    """After the company registration commit: True only the first time (should always be True for a fresh org).
    Sends CompleteRegistration to Meta CAPI. Never raises; own commit."""
    try:
        created = claim(cursor, org_id, COMPANY_CREATED)
        conn.commit()
        if created:
            _schedule_capi(org_id, COMPANY_CREATED)
        return created
    except Exception:
        logger.exception("company milestone (company_created) failed; registration is unaffected")
        try:
            conn.rollback()
        except Exception:
            pass
        return False
