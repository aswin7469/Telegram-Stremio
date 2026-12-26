from fastapi import APIRouter, Depends, HTTPException

from Backend.fastapi.routes.api_routes import manual_add_media_api
from Backend.fastapi.security.credentials import require_auth
from Backend.logger import LOGGER

router = APIRouter()


@router.post("/api/media/manual-add/batch")
async def manual_add_batch(payload: dict, _: bool = Depends(require_auth)):
    items = payload.get("items", payload)
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise HTTPException(status_code=400, detail="Provide 1 to 100 items.")
    results = []
    for index, item in enumerate(items, start=1):
        try:
            if not isinstance(item, dict):
                raise ValueError("Each item must be a JSON object.")
            await manual_add_media_api(dict(item))
            results.append({"index": index, "ok": True})
        except HTTPException as exc:
            results.append({"index": index, "ok": False, "error": exc.detail})
        except Exception as exc:
            results.append({"index": index, "ok": False, "error": str(exc)})
    succeeded = sum(r["ok"] for r in results)
    LOGGER.info(f"Manual JSON import: {succeeded}/{len(results)} added")
    return {"succeeded": succeeded, "failed": len(results) - succeeded, "results": results}
