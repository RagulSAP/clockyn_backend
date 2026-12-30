from fastapi import HTTPException
from core_functions.db_function import get_db_connection, return_connection
from datetime import datetime
from utils.timezone import get_utc_now, IST
from pydantic import BaseModel
from typing import List, Optional
import logging
import os
import uuid
from psycopg2.extras import RealDictCursor
from core_functions import data_lifecycle

logger = logging.getLogger(__name__)   # was missing: the error paths below called logger.exception and raised NameError instead of a 500


class AddCompanyRequest(BaseModel):
    user_id: str
    mobile_number: Optional[str] = None
    email: Optional[str] = None
    org_name: str
    org_address: str
    org_gst: str = ''
    gst_number: Optional[str] = None
    departments: List[str] = []
    branches: List[str]
    pan_number: Optional[str] = None
    company_website: Optional[str] = None
    cin_number: Optional[str] = None
    tan_number: Optional[str] = None
    msme_number: Optional[str] = None
    business_category: Optional[str] = None
    state: Optional[str] = None
    district: Optional[str] = None
    pincode: Optional[int] = None
    max_sessions_per_day: Optional[int] = None

async def add_company(data: AddCompanyRequest):
    if not all([data.user_id, data.org_name, data.branches]):
        raise HTTPException(status_code=400, detail="User ID, company name, and branches are required")
        
    if not data.branches or len(data.branches) == 0:
        raise HTTPException(status_code=400, detail="At least one branch is required")
    
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        # Check if user exists
        cursor.execute("SELECT * FROM users WHERE user_id = %s", (data.user_id,))
        existing_user = cursor.fetchone()
        if not existing_user:
            raise HTTPException(status_code=400, detail="User not found")
        
        # Generate separate org_id for the new company
        org_id = str(uuid.uuid4())
        
        # Insert organization with separate org_id and parent_id = user_id
        cursor.execute(
            "INSERT INTO org_info (org_id, org_name, org_address, org_latitude, org_longitude, org_gst, parent_id, state, district, pincode, created_at) VALUES (%s, %s, %s, 0, 0, %s, %s, %s, %s, %s, %s)",
            (org_id, data.org_name, data.org_address, data.org_gst, data.user_id, data.state, data.district, data.pincode, get_utc_now())
        )
        
        # Insert branches
        branch_ids = []
        for branch_name in data.branches:
            if branch_name.strip():
                # Get next branch_id (auto-increment)
                cursor.execute("SELECT COALESCE(MAX(branch_id), 0) + 1 as next_id FROM branch_info")
                branch_id = cursor.fetchone()['next_id']
                cursor.execute(
                    "INSERT INTO branch_info (branch_id, org_id, branch_name, branch_address, gps_location, status, created_at) VALUES (%s, %s, %s, %s, POINT(0, 0), %s, %s)",
                    (branch_id, org_id, branch_name.strip(), '', 1, get_utc_now())
                )
                branch_ids.append(branch_id)
        
        # Insert departments (if provided and not empty)
        dept_ids = []
        departments_to_insert = [d.strip() for d in data.departments if d.strip()]
        if departments_to_insert:
            for dept_name in departments_to_insert:
                dept_id = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO dept_info (org_id, dept_id, dept_name, created_at) VALUES (%s, %s, %s, %s)",
                    (org_id, dept_id, dept_name, get_utc_now())
                )
                dept_ids.append(dept_id)
        
        # Insert company additional info if provided
        if any([data.pan_number, data.company_website, data.cin_number, data.tan_number, data.msme_number, data.business_category, data.gst_number]):
            cursor.execute(
                "INSERT INTO company_additional_info (user_id, org_id, pan_number, company_website, cin_number, tan_number, msme_number, business_category, gst_number, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (data.user_id, org_id, data.pan_number or '', data.company_website or '', data.cin_number or '', data.tan_number or '', data.msme_number or '', data.business_category or '', data.gst_number or '', get_utc_now())
            )
        
        # Insert default attendance rule (max_sessions_per_day defaults to 3)
        max_sessions = max(1, min(10, data.max_sessions_per_day)) if data.max_sessions_per_day is not None else 3
        cursor.execute(
            """INSERT INTO attendance_rule (org_id, late_punch_in_count, consider_as, grace_minutes, max_sessions_per_day, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (org_id) DO NOTHING""",
            (org_id, 3, 'Half Day', 0, max_sessions, get_utc_now(), get_utc_now())
        )

        conn.commit()

        return {
            "success": True,
            "message": "Company added successfully!",
            "user_id": data.user_id,
            "org_id": org_id,
            "org_name": data.org_name,
            "role_id": 1
        }
        
    except Exception as e:
        conn.rollback()
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to add company")
    finally:
        cursor.close()
        return_connection(conn)

async def get_company_details(org_id: str):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        # Get organization details with user info
        cursor.execute(
            "SELECT o.*, u.mobile_number, u.email FROM org_info o LEFT JOIN users u ON o.parent_id = u.user_id WHERE o.org_id = %s",
            (org_id,)
        )
        company = cursor.fetchone()
        
        if not company:
            raise HTTPException(status_code=404, detail="Company not found")
        
        # Get org logo URL from S3
        from ml.s3 import get_org_logo_url
        logo_url = get_org_logo_url(org_id)
        company['org_logo'] = logo_url
        company['logo_url'] = logo_url
        
        # Get additional company info if exists
        cursor.execute(
            "SELECT * FROM company_additional_info WHERE org_id = %s",
            (org_id,)
        )
        additional_info = cursor.fetchone()
        
        if additional_info:
            company.update(additional_info)

        # Fetch per-org attendance rule settings
        cursor.execute(
            "SELECT max_sessions_per_day FROM attendance_rule WHERE org_id = %s",
            (org_id,)
        )
        att_rule = cursor.fetchone()
        company['max_sessions_per_day'] = att_rule['max_sessions_per_day'] if att_rule else 3

        return {
            "success": True,
            "data": company
        }
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to get company details")
    finally:
        cursor.close()
        return_connection(conn)

async def get_user_companies(user_id: str):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        cursor.execute(
            "SELECT org_id, org_name, org_address, org_gst, created_at FROM org_info WHERE parent_id = %s ORDER BY created_at ASC",
            (user_id,)
        )
        companies = cursor.fetchall()
        
        return {
            "success": True,
            "data": companies
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to get user companies")
    finally:
        cursor.close()
        return_connection(conn)

async def delete_company(org_id: str, user_id: str):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        # Check total companies for user
        cursor.execute(
            "SELECT COUNT(*) as count FROM org_info WHERE parent_id = %s",
            (user_id,)
        )
        count = cursor.fetchone()['count']
        
        if count <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the only company")
        
        # Delete all staff in this organization
        cursor.execute("DELETE FROM users WHERE parent_id = %s", (org_id,))
        
        # Delete company additional info
        cursor.execute("DELETE FROM company_additional_info WHERE org_id = %s", (org_id,))
        
        # Delete departments
        cursor.execute("DELETE FROM dept_info WHERE org_id = %s", (org_id,))
        
        # Delete branches
        cursor.execute("DELETE FROM branch_info WHERE org_id = %s", (org_id,))
        
        # Delete shifts
        cursor.execute("DELETE FROM shift WHERE org_id = %s", (org_id,))
        
        # Delete company
        cursor.execute("DELETE FROM org_info WHERE org_id = %s AND parent_id = %s", (org_id, user_id))
        
        conn.commit()
        
        # Get remaining companies for this user
        cursor.execute(
            "SELECT org_id, org_name, org_address, org_gst, created_at FROM org_info WHERE parent_id = %s ORDER BY created_at ASC",
            (user_id,)
        )
        remaining_companies = cursor.fetchall()
        
        return {
            "success": True, 
            "message": "Company deleted successfully",
            "remaining_companies": remaining_companies
        }
        
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail="Failed to delete company")
    finally:
        cursor.close()
        return_connection(conn)

async def update_company(org_id: str, data: AddCompanyRequest):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    
    try:
        # Update org_info
        cursor.execute(
            "UPDATE org_info SET org_name = %s, org_address = %s, org_gst = %s, state = %s, district = %s, pincode = %s, updated_at = %s WHERE org_id = %s",
            (data.org_name, data.org_address, data.org_gst, data.state, data.district, data.pincode, get_utc_now(), org_id)
        )
        
        # Get parent_id for user updates
        cursor.execute("SELECT parent_id FROM org_info WHERE org_id = %s", (org_id,))
        org = cursor.fetchone()
        
        if org and org['parent_id']:
            # Update mobile and email in users table if provided
            if data.mobile_number or data.email:
                if data.mobile_number and data.email:
                    cursor.execute(
                        "UPDATE users SET mobile_number = %s, email = %s WHERE user_id = %s",
                        (data.mobile_number, data.email, org['parent_id'])
                    )
                elif data.mobile_number:
                    cursor.execute(
                        "UPDATE users SET mobile_number = %s WHERE user_id = %s",
                        (data.mobile_number, org['parent_id'])
                    )
                else:
                    cursor.execute(
                        "UPDATE users SET email = %s WHERE user_id = %s",
                        (data.email, org['parent_id'])
                    )
            
            # Update or insert company additional info
            cursor.execute(
                "SELECT org_id FROM company_additional_info WHERE org_id = %s",
                (org_id,)
            )
            existing_info = cursor.fetchone()
            
            if existing_info:
                cursor.execute(
                    "UPDATE company_additional_info SET pan_number = %s, company_website = %s, cin_number = %s, tan_number = %s, msme_number = %s, business_category = %s, gst_number = %s, updated_at = %s WHERE org_id = %s",
                    (data.pan_number or '', data.company_website or '', data.cin_number or '', data.tan_number or '', data.msme_number or '', data.business_category or '', data.gst_number or '', get_utc_now(), org_id)
                )
            elif any([data.pan_number, data.company_website, data.cin_number, data.tan_number, data.msme_number, data.business_category, data.gst_number]):
                cursor.execute(
                    "INSERT INTO company_additional_info (user_id, org_id, pan_number, company_website, cin_number, tan_number, msme_number, business_category, gst_number, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (org['parent_id'], org_id, data.pan_number or '', data.company_website or '', data.cin_number or '', data.tan_number or '', data.msme_number or '', data.business_category or '', data.gst_number or '', get_utc_now())
                )
        
        # Update branches - delete existing and insert new ones (only if branches provided)
        if data.branches and len(data.branches) > 0:
            # Delete branches not in the new list
            cursor.execute("DELETE FROM branch_info WHERE org_id = %s", (org_id,))
            
            # Insert new branches
            for branch_name in data.branches:
                if branch_name.strip():
                    cursor.execute("SELECT COALESCE(MAX(branch_id), 0) + 1 as next_id FROM branch_info")
                    branch_id = cursor.fetchone()['next_id']
                    cursor.execute(
                        "INSERT INTO branch_info (branch_id, org_id, branch_name, branch_address, gps_location, status, created_at) VALUES (%s, %s, %s, %s, POINT(0, 0), %s, %s)",
                        (branch_id, org_id, branch_name.strip(), '', 1, get_utc_now())
                    )
        
        # Update departments - only if departments provided and not empty
        departments_to_insert = [d.strip() for d in data.departments if d.strip()]
        if departments_to_insert:
            # Check existing departments
            cursor.execute("SELECT dept_name FROM dept_info WHERE org_id = %s", (org_id,))
            existing_depts = [row['dept_name'] for row in cursor.fetchall()]

            # Only update if departments changed
            if set(departments_to_insert) != set(existing_depts):
                cursor.execute("DELETE FROM dept_info WHERE org_id = %s", (org_id,))

                for dept_name in departments_to_insert:
                    dept_id = str(uuid.uuid4())
                    cursor.execute(
                        "INSERT INTO dept_info (org_id, dept_id, dept_name, created_at) VALUES (%s, %s, %s, %s)",
                        (org_id, dept_id, dept_name, get_utc_now())
                    )

        # Update attendance rule max_sessions_per_day if provided
        if data.max_sessions_per_day is not None:
            max_s = max(1, min(10, data.max_sessions_per_day))
            cursor.execute(
                """INSERT INTO attendance_rule (org_id, late_punch_in_count, consider_as, grace_minutes, max_sessions_per_day, created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (org_id) DO UPDATE SET max_sessions_per_day = EXCLUDED.max_sessions_per_day, updated_at = EXCLUDED.updated_at""",
                (org_id, 3, 'Half Day', 0, max_s, get_utc_now(), get_utc_now())
            )

        conn.commit()
        
        return {
            "success": True,
            "message": "Company updated successfully!",
            "org_id": org_id,
            "org_name": data.org_name
        }
        
    except Exception as e:
        conn.rollback()
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to update company")
    finally:
        cursor.close()
        return_connection(conn)


async def request_account_deletion(user_id: str):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("""
            SELECT u.user_id, u.mobile_number, u.email, o.org_name
            FROM users u
            LEFT JOIN org_info o ON o.parent_id = u.user_id
            WHERE u.user_id = %s
            LIMIT 1
        """, (user_id,))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        cursor.execute(
            "SELECT request_id FROM account_deletion_requests WHERE user_id = %s AND status = 'pending'",
            (user_id,)
        )
        if cursor.fetchone():
            return {"success": True, "message": "Deletion request already submitted. Awaiting admin review."}

        request_id = str(uuid.uuid4())
        cursor.execute("""
            INSERT INTO account_deletion_requests (request_id, user_id, org_name, mobile_number, email, status, requested_at)
            VALUES (%s, %s, %s, %s, %s, 'pending', %s)
        """, (request_id, user_id, user["org_name"] or "", user["mobile_number"] or "", user["email"] or "", get_utc_now()))
        conn.commit()
        return {"success": True, "message": "Account deletion request submitted. An admin will review and process it."}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        logger.exception("Unexpected server error")
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        cursor.close()
        return_connection(conn)


async def get_deletion_requests():
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("""
            SELECT request_id, user_id, org_name, mobile_number, email, status,
                   requested_at, actioned_at
            FROM account_deletion_requests
            WHERE status = 'pending'
            ORDER BY requested_at DESC
        """)
        rows = cursor.fetchall()
        return [
            {
                "request_id":   r["request_id"],
                "user_id":      r["user_id"],
                "org_name":     r["org_name"] or "—",
                "mobile":       r["mobile_number"] or "—",
                "email":        r["email"] or "—",
                "status":       r["status"],
                "requested_at": r["requested_at"].strftime("%d %b %Y %H:%M") if r["requested_at"] else "—",
            }
            for r in rows
        ]
    except Exception as e:
        logger.exception("Unexpected server error")
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        cursor.close()
        return_connection(conn)


async def delete_organization(org_id: str, changed_by: str = ""):
    """Console > Organizations > Delete > Hard delete: removes the organisation COMPLETELY and for good (rows gone, not just switched off), staff,
    billing (subscription, orders, payments, invoices), milestones and every other row included, so every app token of its owner, managers
    and staff stops working and their apps sign out on the next request. It does not depend on ACCOUNT_DELETE_ANONYMISE (that setting is for
    the app-side account deletion, which keeps billing records).
    The owner's only organisation: the owner's own login goes too. One of several organisations of the same owner: only that organisation
    and its staff go; the owner and the other organisations stay. Everything runs in ONE transaction. The soft delete (reversible) is
    `gen_dashboard_functions.soft_delete_organization`."""
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("SELECT org_id, parent_id FROM org_info WHERE org_id = %s", (org_id,))
        org = cursor.fetchone()
        if not org:
            raise HTTPException(status_code=404, detail="Organization not found")
        owner = org["parent_id"]
        siblings = []
        if owner:
            cursor.execute("SELECT org_id FROM org_info WHERE parent_id = %s", (owner,))
            siblings = [r["org_id"] for r in cursor.fetchall()]
        cursor.execute("SELECT user_id FROM users WHERE parent_id = %s AND role_id IN (2, 3)", (org_id,))
        staff_ids = [r["user_id"] for r in cursor.fetchall()]
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected server error")
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        cursor.close()
        return_connection(conn)

    logger.warning("organization hard delete: org=%s owner=%s by=%s", org_id, owner, (changed_by or "")[:60])
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if owner and len(siblings) <= 1:
            # the owner's only organisation: the owner's own login goes too
            face_user_ids = _hard_delete_account(cursor, owner, purge_residue=True)
        else:
            from core_functions import referral_functions
            referral_functions.delete_org_referral_data(cursor, [org_id])
            face_user_ids = _hard_delete_org(cursor, org_id)
            _purge_org_residue(cursor, [org_id], face_user_ids)
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        logger.exception("organization delete failed")
        raise HTTPException(status_code=500, detail="Failed to delete organization")
    finally:
        cursor.close()
        return_connection(conn)
    for face_user_id in face_user_ids:         # best effort, never raises (failures are logged)
        data_lifecycle.remove_face_data(face_user_id)
    result = {"success": True, "message": "Organization and all its data deleted successfully"}

    # staff with a live push / SSE session are signed out at once (best effort; their tokens are already refused)
    try:
        from core_functions.session_registry import force_logout_user
        for uid in staff_ids:
            await force_logout_user(uid)
    except Exception:
        logger.exception("force logout after organization delete failed")
    return result


async def process_deletion_request(user_id: str):
    """Console > Account deletion: the operator deletes the account of an owner who asked for it (`POST /company/request-deletion/{user_id}`).
    Only an account with a PENDING request can be processed here (this operator route cannot be used to delete any other account), and the
    deletion itself is `delete_user_account`: the owner's and every staff member's rows go (or are anonymised), so their app tokens stop
    working and every signed-in device, the staff's included, is signed out on its next request. The request row is marked `deleted`."""
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("SELECT 1 AS ok FROM account_deletion_requests WHERE user_id = %s AND status = 'pending' LIMIT 1", (user_id,))
        pending = cursor.fetchone()
    except Exception:
        logger.exception("Unexpected server error")
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        cursor.close()
        return_connection(conn)
    if not pending:
        raise HTTPException(status_code=404, detail="No pending deletion request for this account")
    return await delete_user_account(user_id)


def account_delete_anonymises() -> bool:
    """ACCOUNT_DELETE_ANONYMISE (default OFF = the hard delete below). ON: personal data is anonymised in place
    (core_functions/data_lifecycle.py::anonymise_account, planner D-14) and every row and reference stays."""
    return (os.getenv("ACCOUNT_DELETE_ANONYMISE") or "").strip().lower() in ("1", "true", "yes", "on")


def _hard_delete_org(cursor, org_id: str) -> List[str]:
    """Permanently deletes ONE organisation and everything of it: its staff and managers (with their attendance, payroll, requests, ...),
    its leads, shifts, holidays, payslips, departments, branches and the org_info row. The caller owns the transaction (commit / rollback),
    the referral rows, the owner's own user row and the face-data cleanup after the commit. Returns the staff user ids (for that cleanup)."""
    # Get all staff/employees in this organization
    cursor.execute("SELECT user_id FROM users WHERE parent_id = %s", (org_id,))
    staff_users = cursor.fetchall()

    # Delete staff-related data
    for staff in staff_users:
        staff_user_id = staff['user_id']
        cursor.execute("DELETE FROM users_additional_info WHERE user_id = %s", (staff_user_id,))
        cursor.execute("DELETE FROM attendance WHERE user_id = %s", (staff_user_id,))
        cursor.execute("DELETE FROM payroll WHERE user_id = %s", (staff_user_id,))
        cursor.execute("DELETE FROM odometer_readings WHERE user_id = %s", (staff_user_id,))
        cursor.execute("DELETE FROM travel_bill_expenses WHERE user_id = %s", (staff_user_id,))
        cursor.execute("DELETE FROM incentive_templates WHERE user_id = %s", (staff_user_id,))
        # Delete requests and leave_dates
        cursor.execute("DELETE FROM leave_dates WHERE request_id IN (SELECT request_id FROM requests WHERE user_id = %s)", (staff_user_id,))
        cursor.execute("DELETE FROM requests WHERE user_id = %s", (staff_user_id,))
    
    # Delete all staff in this organization
    cursor.execute("DELETE FROM users WHERE parent_id = %s", (org_id,))
    
    # Delete org-related data
    cursor.execute("DELETE FROM leads_assignment_info WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM leads_info WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM leads_category_info WHERE org_id = %s", (org_id,))
    # Delete incentive details first
    cursor.execute("DELETE FROM incentive_count_details WHERE incentive_id IN (SELECT incentive_id FROM incentive_templates WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM incentive_turnover_details WHERE incentive_id IN (SELECT incentive_id FROM incentive_templates WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM incentive_overtime_details WHERE incentive_id IN (SELECT incentive_id FROM incentive_templates WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM incentive_bonus_details WHERE incentive_id IN (SELECT incentive_id FROM incentive_templates WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM incentive_templates WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM shift WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM manager_permissions WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM company_additional_info WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM firm_holidays WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM daily_hourly_wages WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM activity_tracking WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM payslip_add_earnings WHERE pay_slip_id IN (SELECT pay_slip_id FROM pay_slip WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM payslip_add_deduction WHERE pay_slip_id IN (SELECT pay_slip_id FROM pay_slip WHERE org_id = %s)", (org_id,))
    cursor.execute("DELETE FROM pay_slip WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM dept_info WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM branch_info WHERE org_id = %s", (org_id,))
    cursor.execute("DELETE FROM org_info WHERE org_id = %s", (org_id,))
    return [s['user_id'] for s in staff_users]


# What `_hard_delete_org` does not clear. Used ONLY by the Console's "Hard delete" (Organizations page), which promises that nothing of the
# organisation is left: billing (subscription, orders, payments, invoices, the free trial), the company milestones, the Meta event log, chat,
# announcements, app events and the rest. The app-side account deletion keeps billing records on purpose and does not call this.
# Every table that has an org_id column must be listed here or in `_hard_delete_org`: tests/test_soft_delete_organization_pg.py scans the
# whole schema and fails when a table is missing, so a new table cannot be forgotten.
_ORG_RESIDUE_TABLES = (
    "advance_details", "announcement", "app_event", "assigned_incentives", "assigned_wages", "attendance", "attendance_rule",
    "broadcast_recipient", "carry_forward_requests", "company_milestone", "email_log", "face_attempt_log", "free_trial",
    "gen_invoices", "gen_orders", "gen_payments", '"group"', "live_chat_message", "live_chat_thread", "manager_assignments",
    "meta_event_log", "org_allowance_rate", "org_holidays", "org_off_days", "payroll", "requests", "salary_payments",
    "staff_location_logs", "subscription", "support_video_view", "travel_bill_expenses", "odometer_readings",
)
_USER_RESIDUE_TABLES = ("install_attribution", "meta_identity", "user_push_tokens")      # keyed by user_id only


def _purge_org_residue(cursor, org_ids: List[str], user_ids: List[str]) -> None:
    """Deletes the rows of the organisations `org_ids` and of the people `user_ids` that `_hard_delete_org` leaves behind (see above).
    The caller owns the transaction. Table names are constants of this module, never request data."""
    if org_ids:
        cursor.execute(
            "DELETE FROM announcement_recipients WHERE announcement_id IN (SELECT announcement_id FROM announcement WHERE org_id = ANY(%s))",
            (list(org_ids),))
        cursor.execute("DELETE FROM leave_dates WHERE request_id IN (SELECT request_id FROM requests WHERE org_id = ANY(%s))", (list(org_ids),))
        for table in _ORG_RESIDUE_TABLES:
            cursor.execute(f"DELETE FROM {table} WHERE org_id = ANY(%s)", (list(org_ids),))
    if user_ids:
        cursor.execute("DELETE FROM announcement_recipients WHERE user_id = ANY(%s)", (list(user_ids),))
        for table in _USER_RESIDUE_TABLES:
            cursor.execute(f"DELETE FROM {table} WHERE user_id = ANY(%s)", (list(user_ids),))


def _hard_delete_account(cursor, user_id: str, purge_residue: bool = False) -> List[str]:
    """The complete deletion of an owner's account inside the caller's transaction: every organisation of the owner (with its staff and data),
    the referral rows, the owner's own rows, and the pending deletion request marked `deleted`. `purge_residue` also removes billing and the
    other rows `_hard_delete_org` leaves (the Console's Hard delete). Returns the user ids whose face data is removed after the commit."""
    cursor.execute("SELECT org_id FROM org_info WHERE parent_id = %s", (user_id,))
    orgs = cursor.fetchall()
    face_user_ids = [user_id]      # whose Rekognition faces are deleted after the commit

    # Refer & Earn: the organisations' referral code and rewards go with the account (never fails the deletion)
    from core_functions import referral_functions
    referral_functions.delete_org_referral_data(cursor, [o['org_id'] for o in orgs])

    for org in orgs:
        face_user_ids.extend(_hard_delete_org(cursor, org['org_id']))

    # Delete user's own data
    cursor.execute("DELETE FROM users_additional_info WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM company_additional_info WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
    if purge_residue:
        _purge_org_residue(cursor, [o['org_id'] for o in orgs], face_user_ids)

    # Mark any pending deletion request as actioned: in the SAME transaction as the deletes (one commit)
    cursor.execute(
        "UPDATE account_deletion_requests SET status = 'deleted', actioned_at = %s WHERE user_id = %s AND status = 'pending'",
        (get_utc_now(), user_id)
    )
    return face_user_ids


async def delete_user_account(user_id: str):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if account_delete_anonymises():
            # ONE transaction: any failure rolls everything back, S3 objects are removed only after the commit
            cursor.execute("SELECT user_id FROM users WHERE user_id = %s", (user_id,))
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="User not found")
            summary = data_lifecycle.anonymise_account(cursor, user_id)
            conn.commit()
            data_lifecycle.finish_account_cleanup(summary)
            return {"success": True, "message": "Account deleted and personal data anonymised successfully"}

        face_user_ids = _hard_delete_account(cursor, user_id)      # every organisation of the owner, the owner's rows, the pending request
        conn.commit()
        for face_user_id in face_user_ids:         # best effort, never raises (failures are logged)
            data_lifecycle.remove_face_data(face_user_id)
        return {"success": True, "message": "Account and all related data deleted successfully"}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Failed to delete account")
    finally:
        cursor.close()
        return_connection(conn)

