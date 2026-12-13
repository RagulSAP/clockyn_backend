"""Marketing broadcasts, APP side: the inbox of "Offers & Updates" in the Clockyn app (see core_functions/broadcast_functions.py).

Bearer-token routes for EVERY role (admin, manager, staff): `user_id` and `org_id` are the caller's, checked by the auth layer exactly
like the live-chat routes (core_functions/auth_policy.py: user / org keys of the query string and of the body). A user only ever sees
the broadcasts addressed to them (rows of broadcast_recipient with their user_id and org_id), never anyone else's. Not plan-gated on
purpose: a customer whose plan lapsed is exactly who offers and renewal notices are for. The Clockyn team writes them through
router/gen_broadcast.py.

  GET /broadcasts/inbox?user_id=&org_id=&limit=30&before_id=   newest first; before_id = the previous page's next_before_id
  GET /broadcasts/unread-count?user_id=&org_id=                -> {"unread": n}
  PUT /broadcasts/read      {user_id, org_id, broadcast_id}    idempotent; not a recipient / deleted -> 404
  PUT /broadcasts/read-all  {user_id, org_id}                  -> {"success": true, "updated": n}
"""
from typing import Optional

from fastapi import APIRouter, Query

from core_functions import broadcast_functions as bc

router = APIRouter(tags=["broadcast"])


@router.get("/broadcasts/inbox")
async def broadcast_inbox_route(user_id: str = Query(...), org_id: str = Query(...), limit: int = Query(30, ge=1, le=100),
                                before_id: Optional[int] = Query(None, ge=1)):
    return await bc.app_inbox(user_id, org_id, limit, before_id)


@router.get("/broadcasts/unread-count")
async def broadcast_unread_count_route(user_id: str = Query(...), org_id: str = Query(...)):
    return await bc.app_unread_count(user_id, org_id)


@router.put("/broadcasts/read")
async def broadcast_read_route(req: bc.AppReadRequest):
    return await bc.app_mark_read(req)


@router.put("/broadcasts/read-all")
async def broadcast_read_all_route(req: bc.AppReadAllRequest):
    return await bc.app_mark_all_read(req)
