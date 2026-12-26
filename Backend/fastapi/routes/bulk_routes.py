from fastapi import APIRouter, Depends, HTTPException

from Backend import db
from Backend.fastapi.routes.api_routes import add_custom_catalog_item_api, delete_media_api
from Backend.fastapi.security.credentials import require_auth
from Backend.helper.media_bulk import bulk_library

router = APIRouter()


@router.post("/api/media/bulk")
async def bulk_media(payload: dict, _: bool = Depends(require_auth)):
    try:
        return await bulk_library(db, payload, delete_media_api, add_custom_catalog_item_api)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
