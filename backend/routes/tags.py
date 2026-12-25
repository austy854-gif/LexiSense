from fastapi import APIRouter, Body, HTTPException, status, Depends
from typing import Annotated, List, Optional
from datetime import datetime, timezone
import logging

from models.contract import MAX_TAGS, Tag
from utils.auth import get_current_user
from utils.policy import require_contract_write
from routes.billing import assert_org_writable

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tags", tags=["Tags"])

db = None


def init_db(database):
    global db
    db = database


@router.get("", response_model=List[str])
async def list_organization_tags(current_user: dict = Depends(get_current_user)):
    """Get all unique tags used across the organization."""
    pipeline = [
        {"$match": {"organizationId": current_user["organizationId"]}},
        {"$unwind": "$tags"},
        {"$group": {"_id": "$tags"}},
        {"$sort": {"_id": 1}},
    ]
    results = await db.contracts.aggregate(pipeline).to_list(500)
    return [r["_id"] for r in results]


@router.post("/{contract_id}")
async def add_tags(
    contract_id: str,
    tags: Annotated[List[Tag], Body(max_length=MAX_TAGS)],
    current_user: dict = Depends(get_current_user),
):
    """Add tags to a contract."""
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "id": 1, "organizationId": 1, "uploadedBy": 1},
    )
    if not contract:
        raise HTTPException(status_code=404, detail="Contract not found")
    require_contract_write(current_user, contract, "contract_edit")

    cleaned = list(set(t.strip().lower() for t in tags if t.strip()))
    await db.contracts.update_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {
            "$addToSet": {"tags": {"$each": cleaned}},
            "$set": {"updatedAt": datetime.now(timezone.utc).isoformat()},
        },
    )
    updated = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "tags": 1},
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Contract not found")
    return {"tags": updated.get("tags", [])}


@router.delete("/{contract_id}/{tag}")
async def remove_tag(
    contract_id: str,
    tag: str,
    current_user: dict = Depends(get_current_user),
):
    """Remove a tag from a contract."""
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "id": 1, "organizationId": 1, "uploadedBy": 1},
    )
    if not contract:
        raise HTTPException(status_code=404, detail="Contract not found")
    require_contract_write(current_user, contract, "contract_edit")

    await db.contracts.update_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {
            "$pull": {"tags": tag},
            "$set": {"updatedAt": datetime.now(timezone.utc).isoformat()},
        },
    )
    updated = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "tags": 1},
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Contract not found")
    return {"tags": updated.get("tags", [])}


@router.patch("/{contract_id}/category")
async def update_category(
    contract_id: str,
    category: str,
    current_user: dict = Depends(get_current_user),
):
    """Update the category of a contract."""
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "id": 1, "organizationId": 1, "uploadedBy": 1},
    )
    if not contract:
        raise HTTPException(status_code=404, detail="Contract not found")
    require_contract_write(current_user, contract, "contract_edit")

    await db.contracts.update_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {
            "$set": {
                "category": category,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }
        },
    )
    return {"category": category}
