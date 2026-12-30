from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from core_functions.operator_auth import operator_id, require_operator, require_operator_super
from core_functions.support_video_functions import (
    VideoCreateRequest,
    VideoUpdateRequest,
    VideoUploadUrlRequest,
    create_support_video,
    create_video_upload_url,
    delete_support_video,
    list_all_support_videos,
    list_support_video_views,
    update_support_video,
)
from core_functions.support_faq_functions import (
    FaqCreateRequest,
    FaqUpdateRequest,
    create_faq,
    delete_faq,
    list_all_faqs,
    update_faq,
)
from core_functions.gen_dashboard_functions import (
    get_super_admin_stats,
    get_all_users,
    get_all_organizations,
    get_deleted_organizations,
    soft_delete_organization,
    restore_organization,
    get_recent_orgs,
    get_recent_payments,
    get_plan_breakdown,
    get_monthly_revenue,
    get_org_analytics,
    get_admin_profile,
    update_admin_profile,
    update_org_details,
    update_org_status,
    get_user_latest_attendance,
    get_org_info,
    get_org_employees,
    get_user_attendance_range,
    get_active_orgs_today,
    get_org_subscriptions_list,
    get_org_attendance_by_date,
    OrgUpdateRequest,
    OrgStatusRequest,
    OrgDeleteRequest,
)
from core_functions.analytics_functions import clickstream_events, clickstream_summary, purge_clickstream
from core_functions.referral_functions import (
    operator_get_config, operator_referrals, operator_set_config, operator_void_reward,
)
from core_functions import b2c_referral_functions as b2c

# Platform-operator routes: every route of this router goes through the ONE operator guard (core_functions/operator_auth.py).
router = APIRouter(prefix="/gen-dashboard", tags=["gen-dashboard"], dependencies=[Depends(require_operator)])


@router.get("/me")
async def admin_profile(email: str = Query(...)):
    return await get_admin_profile(email)


class UpdateProfileRequest(BaseModel):
    email: str
    name: str


@router.put("/me")
async def update_profile(data: UpdateProfileRequest):
    return await update_admin_profile(data.email, data.name)


@router.get("/stats")
async def dashboard_stats():
    return await get_super_admin_stats()


@router.get("/users/{user_id}/latest-attendance")
async def user_latest_attendance(user_id: str):
    return await get_user_latest_attendance(user_id)


@router.get("/users")
async def all_users():
    return await get_all_users()


@router.get("/organizations")
async def all_organizations():
    return await get_all_organizations()


@router.get("/organizations/deleted")
async def deleted_organizations():
    # Console > Organizations > Deleted tab: the soft-deleted organisations (org_info.status = 2)
    return await get_deleted_organizations()


@router.put("/organizations/{org_id}")
async def edit_organization(org_id: str, data: OrgUpdateRequest):
    return await update_org_details(org_id, data)


@router.get("/recent-orgs")
async def recent_orgs():
    return await get_recent_orgs()


@router.get("/recent-payments")
async def recent_payments():
    return await get_recent_payments()


@router.get("/plan-breakdown")
async def plan_breakdown():
    return await get_plan_breakdown()


@router.get("/monthly-revenue")
async def monthly_revenue():
    return await get_monthly_revenue()


@router.get("/org-analytics/{org_id}")
async def org_analytics(org_id: str, days: int = Query(default=7)):
    return await get_org_analytics(org_id, days)


@router.post("/organizations/{org_id}/activate")
async def activate_org(org_id: str, data: OrgStatusRequest):
    return await update_org_status(org_id, 1, data.changed_by)


@router.post("/organizations/{org_id}/deactivate")
async def deactivate_org(org_id: str, data: OrgStatusRequest):
    return await update_org_status(org_id, 0, data.changed_by)


@router.delete("/organizations/{org_id}")
async def delete_org(org_id: str, data: OrgDeleteRequest):
    # Console > Organizations > Delete, two modes. "soft" (the default): the organisation is only marked deleted (org_info.status = 2) and
    # can be restored. "hard": a COMPLETE deletion (rows removed, staff included), also used by "Delete permanently" on the Deleted tab.
    # Deactivate / activate stay on the two routes above.
    if data.mode == "soft":
        return await soft_delete_organization(org_id, data.changed_by)
    from core_functions.company_functions import delete_organization
    return await delete_organization(org_id, data.changed_by)


@router.post("/organizations/{org_id}/restore")
async def restore_org(org_id: str, data: OrgStatusRequest):
    return await restore_organization(org_id, data.changed_by)


@router.get("/org/{org_id}/info")
async def get_org_info_route(org_id: str):
    return await get_org_info(org_id)


@router.get("/org/{org_id}/employees")
async def get_org_employees_route(org_id: str):
    return await get_org_employees(org_id)


@router.get("/users/{user_id}/attendance-range")
async def get_user_attendance_range_route(user_id: str, from_date: str = Query(...), to_date: str = Query(...)):
    return await get_user_attendance_range(user_id, from_date, to_date)


@router.get("/active-orgs")
async def get_active_orgs_today_route():
    return await get_active_orgs_today()


@router.get("/org-subscriptions")
async def get_org_subscriptions_list_route():
    return await get_org_subscriptions_list()


# ── Refer & Earn: read = any operator, voiding a reward = super admin (role_id 1) ──────────────────────────────────────
@router.get("/referrals")
async def referrals_route(status: str = Query("all"), q: str = Query("", max_length=100)):
    return await operator_referrals(status, q)


@router.post("/referrals/rewards/{reward_id}/void", dependencies=[Depends(require_operator_super)])
async def referral_reward_void_route(reward_id: int):
    return await operator_void_reward(reward_id)


# ── Refer & Earn settings: the C2C discount percent (read = any operator, change = super admin) ───────────────────────────
class ReferralConfigRequest(BaseModel):
    c2c_percent: Any = None


@router.get("/referrals/config")
async def referral_config_route():
    return await operator_get_config()


@router.put("/referrals/config")
async def referral_config_save_route(body: ReferralConfigRequest, request: Request, _guard: str = Depends(require_operator_super)):
    return await operator_set_config(body.c2c_percent, operator_id(request))


# ── B2C referral: promoter codes, the customers they brought in, commission payouts (read = any operator, write = super admin) ──
class B2CPartnerRequest(BaseModel):
    # Loose types on purpose: the validator in core_functions/b2c_referral_functions.py answers 400 with the field's name.
    code: Optional[str] = None
    platform: Any = None
    channel_name: Any = None
    channel_url: Any = None
    contact_name: Any = None
    phone: Any = None
    email: Any = None
    address: Any = None
    notes: Any = None
    discount_percent: Any = None
    reward_valid_days: Any = None
    commission_type: Any = None
    commission_value: Any = None
    status: Optional[str] = None


class B2CPayoutRequest(BaseModel):
    amount: Any = None
    paid_on: Any = None
    reference: Any = None
    note: Any = None


class B2CPayoutVoidRequest(BaseModel):
    reason: Any = None


@router.get("/referrals/b2c")
async def b2c_partners_route(q: str = Query("", max_length=100), status: str = Query("all")):
    return await b2c.operator_list_partners(q, status)


@router.post("/referrals/b2c")
async def b2c_partner_create_route(body: B2CPartnerRequest, request: Request, _guard: str = Depends(require_operator_super)):
    return await b2c.operator_create_partner(body.dict(), operator_id(request))


@router.get("/referrals/b2c/{partner_id}")
async def b2c_partner_detail_route(partner_id: int):
    return await b2c.operator_partner_detail(partner_id)


@router.put("/referrals/b2c/{partner_id}", dependencies=[Depends(require_operator_super)])
async def b2c_partner_update_route(partner_id: int, body: B2CPartnerRequest):
    return await b2c.operator_update_partner(partner_id, body.dict())


@router.post("/referrals/b2c/{partner_id}/payouts")
async def b2c_partner_payout_route(partner_id: int, body: B2CPayoutRequest, request: Request,
                                   _guard: str = Depends(require_operator_super)):
    return await b2c.operator_record_payout(partner_id, body.dict(), operator_id(request))


@router.get("/org/{org_id}/attendance/{date}")
async def get_org_attendance_by_date_route(org_id: str, date: str):
    return await get_org_attendance_by_date(org_id, date)


# ── Video Hub (guide videos of the app's Support tab): read = any operator, write = super admin (role_id 1) ──────────
@router.get("/support-videos")
async def support_videos_list_route():
    return await list_all_support_videos()


@router.post("/support-videos/upload-url", dependencies=[Depends(require_operator_super)])
async def support_video_upload_url_route(data: VideoUploadUrlRequest):
    return await create_video_upload_url(data)


@router.post("/support-videos", dependencies=[Depends(require_operator_super)])
async def support_video_create_route(data: VideoCreateRequest):
    return await create_support_video(data)


@router.put("/support-videos/{video_id}", dependencies=[Depends(require_operator_super)])
async def support_video_update_route(video_id: int, data: VideoUpdateRequest):
    return await update_support_video(video_id, data)


@router.delete("/support-videos/{video_id}", dependencies=[Depends(require_operator_super)])
async def support_video_delete_route(video_id: int):
    return await delete_support_video(video_id)


@router.get("/support-video-views")
async def support_video_views_route(video_id: Optional[int] = Query(None), limit: int = Query(1000)):
    return await list_support_video_views(video_id, limit)


# ── Clickstream (screen views and button taps of the app + product insights): read = any operator, purge = super admin ──
@router.get("/clickstream/summary")
async def clickstream_summary_route(days: int = Query(30, ge=1, le=180), platform: Optional[str] = Query(None), role: Optional[int] = Query(None)):
    return await clickstream_summary(days, platform, role)


@router.get("/clickstream/events")
async def clickstream_events_route(
    limit: int = Query(200, ge=1, le=1000),
    org_id: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    event_type: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
):
    return await clickstream_events(limit, org_id, user_id, event_type, q)


@router.post("/clickstream/purge", dependencies=[Depends(require_operator_super)])
async def clickstream_purge_route(days: int = Query(180, ge=30)):
    return await purge_clickstream(days)


# ── FAQ Hub (FAQs of the app's Support tab): read = any operator, write = super admin (role_id 1) ───────────────────
@router.get("/faqs")
async def support_faqs_list_route():
    return await list_all_faqs()


@router.post("/faqs", dependencies=[Depends(require_operator_super)])
async def support_faq_create_route(data: FaqCreateRequest):
    return await create_faq(data)


@router.put("/faqs/{faq_id}", dependencies=[Depends(require_operator_super)])
async def support_faq_update_route(faq_id: int, data: FaqUpdateRequest):
    return await update_faq(faq_id, data)


@router.delete("/faqs/{faq_id}", dependencies=[Depends(require_operator_super)])
async def support_faq_delete_route(faq_id: int):
    return await delete_faq(faq_id)


@router.post("/referrals/b2c/{partner_id}/payouts/{payout_id}/void")
async def b2c_payout_void_route(partner_id: int, payout_id: int, request: Request, body: B2CPayoutVoidRequest = None,
                                _guard: str = Depends(require_operator_super)):
    return await b2c.operator_void_payout(partner_id, payout_id, (body.dict() if body else {}), operator_id(request))
