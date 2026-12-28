"""Stream list ordering (ported from the old caitlinstream addon).

Resolution first, then single files before multipart, IMAX, HDR flavour, codec,
release source, then each release kept together across its routes, biggest first.
"""
import re

_HDR = (r"(dolby[ ._-]?vision|(?<![a-z0-9])dv(?![a-z0-9]))", r"hdr10[ ._-]?(plus|\+)",
        r"(?<![a-z0-9])hdr10(?![a-z0-9])", r"(?<![a-z0-9])hdr(?![a-z0-9])")
_CODECS = (r"(?<![a-z0-9])av1(?![a-z0-9])", r"(x265|h[ ._-]?265|hevc)", r"(x264|h[ ._-]?264|avc)")
_SOURCES = (r"(remux|blu[ ._-]?ray|bdremux)", r"(web[ ._-]?dl|web[ ._-]?rip|brrip)",
            r"(?<![a-z0-9])(hdtv|dvdrip|cam|cam[ ._-]?rip|hd[-_. ]?cam|telesync|telecine|hd[-_. ]?ts|hd[-_. ]?tc|predvd|pdvd)(?![a-z0-9])")
#----- Route order for one file: Cloudflare, VPS (no suffix), Proxy, Direct
_ROUTES = (("(cloudflare)", 0), ("(proxy)", 2), ("(direct)", 3))


def _first(patterns, text: str) -> int:
    return next((i for i, p in enumerate(patterns) if re.search(p, text)), len(patterns))


def stream_order_key(stream: dict, resolution, ascending: bool = False) -> tuple:
    name = str(stream.get("name") or "")
    filename = str(stream.get("file_name") or stream.get("sort_name") or name)
    text = f"{name} {filename} {stream.get('title') or ''}".lower()
    res = resolution(filename)
    if res <= 1:
        res = resolution(str(stream.get("sort_name") or name))
    size = int(stream.get("size_bytes") or 0)
    route = next((rank for suffix, rank in _ROUTES if name.lower().endswith(suffix)), 1)
    identity = re.sub(r"\s+", " ", filename).strip().casefold()
    return (
        res if ascending else -res,
        int(bool(stream.get("is_part"))),
        0 if re.search(r"(?<![a-z0-9])imax(?![a-z0-9])", text) else 1,
        _first(_HDR, text),
        _first(_CODECS, text),
        _first(_SOURCES, text),
        identity,
        route,
        -size,
    )
