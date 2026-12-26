"""Bounded bulk operations on whole library titles."""
import re

MAX_BATCH = 100


def media_ref(item):
    if not isinstance(item, dict) or item.get("media_type") not in ("movie", "tv"):
        raise ValueError("Each item must specify movie or tv.")
    values = {}
    for field in ("tmdb_id", "db_index"):
        value = item.get(field)
        if isinstance(value, bool) or not re.fullmatch(r"-?\d+", str(value)):
            raise ValueError(f"{field} must be an integer.")
        values[field] = int(value)
    if values["tmdb_id"] == 0 or values["db_index"] < 1:
        raise ValueError("A nonzero title ID and positive database index are required.")
    return {"media_type": item["media_type"], **values}


def ref_key(item):
    return item["media_type"], item["db_index"], item["tmdb_id"]


def normalize_batch(payload):
    action = payload.get("action")
    if action not in ("delete", "add_to_catalogs"):
        raise ValueError("Choose delete or add_to_catalogs.")
    items = payload.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
        raise ValueError(f"Select between 1 and {MAX_BATCH} titles.")
    refs = {}
    for item in items:
        ref = media_ref(item)
        refs[ref_key(ref)] = ref
    if action == "delete" and payload.get("confirm_delete") is not True:
        raise ValueError("Confirm deletion of the titles and their backing Telegram messages.")
    catalogs = payload.get("catalog_ids") or []
    if action == "add_to_catalogs":
        if not isinstance(catalogs, list) or not 1 <= len(catalogs) <= 20:
            raise ValueError("Select between 1 and 20 catalogues.")
        if any(not isinstance(c, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", c) for c in catalogs):
            raise ValueError("Invalid catalogue ID.")
        catalogs = [c.lower() for c in catalogs]
    return action, list(refs.values()), list(dict.fromkeys(catalogs)) if action == "add_to_catalogs" else []


async def bulk_library(db, payload, delete_one, add_one):
    action, refs, catalog_ids = normalize_batch(payload)
    # Validate the whole request before making any changes.
    catalogs = []
    for catalog_id in catalog_ids:
        catalog = await db.get_custom_catalog(catalog_id)
        if not catalog or catalog.get("auto"):
            raise ValueError("Select existing custom catalogues only.")
        catalogs.append(catalog)
    if len(catalogs) > 1 and any(c.get("exclusive") for c in catalogs):
        raise ValueError("An exclusive catalogue cannot be combined with other catalogues.")

    results = []
    for ref in refs:
        completed_catalogs = []
        try:
            if f"storage_{ref['db_index']}" not in db.dbs:
                raise ValueError("The selected database is no longer available.")
            doc = await db.get_document(ref["media_type"], ref["tmdb_id"], ref["db_index"])
            if not doc:
                raise ValueError("Title no longer exists; refresh the library.")
            if action == "delete":
                await delete_one(ref["tmdb_id"], ref["db_index"], ref["media_type"])
            else:
                exclusive = doc.get("exclusive_catalog_id")
                if exclusive and any(c != exclusive for c in catalog_ids):
                    raise ValueError("Remove this title from its exclusive catalogue before assigning another.")
                for catalog_id in catalog_ids:
                    await add_one(catalog_id, ref)
                    completed_catalogs.append(catalog_id)
            results.append({**ref, "ok": True, "catalog_ids": completed_catalogs})
        except Exception as exc:
            results.append(
                {
                    **ref,
                    "ok": False,
                    "error": str(getattr(exc, "detail", None) or exc),
                    "catalog_ids": completed_catalogs,
                }
            )
    succeeded = sum(result["ok"] for result in results)
    return {"results": results, "succeeded": succeeded, "failed": len(results) - succeeded}
