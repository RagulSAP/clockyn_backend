"""Marketing broadcasts, OPERATOR side: the Clockyn team in the web console (ClockynConsole). See core_functions/broadcast_functions.py.

HTTP routes live under /gen-dashboard/broadcasts (an OPERATOR route class: `auth_policy.OPERATOR_RULES` has `/gen-dashboard/*`), each
guarded by `operator_auth.require_operator`. Not the organisation's own "announcement" feature. Paths have NO trailing slash:
the list and the create route are both `/gen-dashboard/broadcasts`.

  GET    /gen-dashboard/broadcasts/filter-options     states / districts / pincodes / categories / plans / sources / versions / platforms
  POST   /gen-dashboard/broadcasts/audience-preview   {audience_role, filters} -> how many organisations / people / devices
  POST   /gen-dashboard/broadcasts/image              multipart `file` (png / jpeg / webp / gif, 5 MB) -> {image_key, image_url}
  POST   /gen-dashboard/broadcasts                    create (send_mode now | schedule)
  GET    /gen-dashboard/broadcasts                    list (?status=&q=&limit=&offset=) -> {items, total}
  GET    /gen-dashboard/broadcasts/{broadcast_id}     one broadcast
  PUT    /gen-dashboard/broadcasts/{broadcast_id}     edit (a SENT message is re-sent to the same recipients); sending -> 409
  POST   /gen-dashboard/broadcasts/{broadcast_id}/cancel
  DELETE /gen-dashboard/broadcasts/{broadcast_id}     soft delete
  GET    /gen-dashboard/broadcasts/{broadcast_id}/recipients   (?state=all|read|unread|failed|no_device&q=&limit=&offset=)
"""
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile

from core_functions import broadcast_functions as bc
from core_functions import operator_auth
from core_functions.operator_auth import require_operator

router = APIRouter(tags=["broadcast-operator"])


def _operator(request: Request) -> Optional[str]:
    """Who writes the message (created_by / updated_by): the verified session e-mail, else the legacy header, else None."""
    return operator_auth.operator_id(request)


# the fixed paths come before /{broadcast_id}
@router.get("/gen-dashboard/broadcasts/filter-options", dependencies=[Depends(require_operator)])
async def broadcast_filter_options_route():
    return await bc.op_filter_options()


@router.post("/gen-dashboard/broadcasts/audience-preview", dependencies=[Depends(require_operator)])
async def broadcast_audience_preview_route(req: bc.AudiencePreviewRequest):
    return await bc.op_audience_preview(req)


@router.post("/gen-dashboard/broadcasts/image", dependencies=[Depends(require_operator)])
async def broadcast_image_route(file: UploadFile = File(...)):
    return await bc.op_upload_image(file)


@router.post("/gen-dashboard/broadcasts", dependencies=[Depends(require_operator)])
async def broadcast_create_route(req: bc.BroadcastCreateRequest, request: Request):
    return await bc.op_create(req, _operator(request))


@router.get("/gen-dashboard/broadcasts", dependencies=[Depends(require_operator)])
async def broadcast_list_route(status: str = Query("all"), q: Optional[str] = Query(None),
                               limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    return await bc.op_list(status, q, limit, offset)


@router.get("/gen-dashboard/broadcasts/{broadcast_id}", dependencies=[Depends(require_operator)])
async def broadcast_get_route(broadcast_id: str):
    return await bc.op_get(broadcast_id)


@router.put("/gen-dashboard/broadcasts/{broadcast_id}", dependencies=[Depends(require_operator)])
async def broadcast_update_route(broadcast_id: str, req: bc.BroadcastUpdateRequest, request: Request):
    return await bc.op_update(broadcast_id, req, _operator(request))


@router.post("/gen-dashboard/broadcasts/{broadcast_id}/cancel", dependencies=[Depends(require_operator)])
async def broadcast_cancel_route(broadcast_id: str, request: Request):
    return await bc.op_cancel(broadcast_id, _operator(request))


@router.delete("/gen-dashboard/broadcasts/{broadcast_id}", dependencies=[Depends(require_operator)])
async def broadcast_delete_route(broadcast_id: str, request: Request):
    return await bc.op_delete(broadcast_id, _operator(request))


@router.get("/gen-dashboard/broadcasts/{broadcast_id}/recipients", dependencies=[Depends(require_operator)])
async def broadcast_recipients_route(broadcast_id: str, state: str = Query("all"), q: Optional[str] = Query(None),
                                     limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    return await bc.op_recipients(broadcast_id, state, q, limit, offset)
