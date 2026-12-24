"""Compatibility stub for the first Meta ad tracking, which was removed.

The Clockyn builds that are already in the stores call `POST /attribution/meta` once, right after a company registers, and ignore the
answer. The route stays so those builds do not get a 404 on every registration; it reads nothing, writes nothing and always answers
that it was received. Ad tracking for Meta and Google will be added again as one new feature; then this stub can go.
"""
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/attribution", tags=["attribution"])


class LegacyAttribution(BaseModel):
    user_id: str = ""


@router.post("/meta")
async def legacy_attribution(data: LegacyAttribution):
    """Accepted and ignored (any other fields of the old body are dropped)."""
    return {"success": True, "message": "Attribution saved"}
