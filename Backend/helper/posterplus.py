"""PostersPlus poster URL templates for Caitlin catalogues.

Supports the Nuvio/Stremio template documented by PostersPlus:
{tmdb_id?}, {imdb_id?}, {id}, {type}, and {shape}.
"""

import re
from urllib.parse import quote, urlsplit

PLACEHOLDERS = {"type", "tmdb_id?", "imdb_id?", "id", "shape"}


def validate_poster_url(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Enter an HTTP(S) PostersPlus URL without credentials or a fragment.")
    parsed.port
    fields = set(re.findall(r"\{([^{}]+)\}", value))
    if fields:
        if fields - PLACEHOLDERS:
            raise ValueError("Unsupported PostersPlus placeholder. Use {tmdb_id?}, {imdb_id?}, {id}, {type}, and {shape}.")
        if "{type}" not in value or "{id}" not in value:
            raise ValueError("PostersPlus URL template must include {id} and {type}.")
        if not any(token in value for token in ("{tmdb_id?}", "{imdb_id?}")):
            raise ValueError("PostersPlus URL template must include {tmdb_id?} or {imdb_id?}.")
        if not parsed.path.rstrip("/").endswith("/poster"):
            raise ValueError("Use the PostersPlus /poster endpoint in the URL.")
    elif parsed.query or parsed.path.rstrip("/").endswith(("/configure", "/manifest.json")):
        raise ValueError("Paste the PostersPlus /poster template or its instance base URL, not a configurator or manifest URL.")
    return value if fields else value.rstrip("/")


def poster_url(template: str, tmdb_id, imdb_id, media_type: str,
               shape: str = "poster", stremio_id: str | None = None) -> str | None:
    if not template:
        return None
    try:
        tmdb = str(int(tmdb_id)) if int(tmdb_id) > 0 else ""
    except (TypeError, ValueError):
        tmdb = ""
    imdb = str(imdb_id or "")
    if not re.fullmatch(r"tt\d+", imdb):
        imdb = ""
    if "{" not in template:
        template = template.rstrip("/") + "/poster?tmdb_id={tmdb_id?}&imdb_id={imdb_id?}&stremio_id={id}&type={type}&shape={shape}"

    values = {
        "type": "series" if media_type in ("tv", "series") else "movie",
        "tmdb_id?": tmdb,
        "imdb_id?": imdb,
        "id": str(stremio_id or imdb or (f"tmdb:{tmdb}" if tmdb else "")),
        "shape": "landscape" if shape == "landscape" else "poster",
    }
    # `{name?}` placeholders are optional: an unavailable value becomes an
    # empty query value, while the Stremio `{id}` must resolve for this template.
    if "{id}" in template and not values["id"]:
        return None
    for key, value in values.items():
        template = template.replace("{" + key + "}", quote(value, safe=":"))
    return template
