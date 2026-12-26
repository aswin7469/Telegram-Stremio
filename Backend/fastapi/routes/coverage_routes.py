from fastapi import APIRouter, Depends, HTTPException

from Backend import db
from Backend.fastapi.security.credentials import require_auth
from Backend.helper.tv_coverage import compute_coverage

router = APIRouter()


@router.get("/api/media/coverage/{tmdb_id}")
async def media_coverage(tmdb_id: int, db_index: int = 1, refresh: bool = False, _: bool = Depends(require_auth)):
    if f"storage_{db_index}" not in db.dbs:
        raise HTTPException(status_code=404, detail="Unknown database")
    doc = await db.get_document("tv", tmdb_id, db_index)
    if not doc:
        raise HTTPException(status_code=404, detail="Series not found")
    return await compute_coverage({**doc, "db_index": db_index}, refresh=refresh)
