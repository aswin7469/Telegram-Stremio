"""Which source resolutions may be ingested."""
import re

RESOLUTIONS = ("360p", "480p", "720p", "1080p", "1440p", "2160p", "other")
_PIXELS = re.compile(r"(?i)(?<![a-z0-9])(\d{3,4})[pi](?![a-z0-9])")


def source_resolution(*texts):
    for text in texts:
        if match := _PIXELS.search(text or ""):
            return match[1] + "p"
        if re.search(r"(?i)(?<![a-z0-9])(?:4k|uhd)(?![a-z0-9])", text or ""):
            return "2160p"
    return None


def rejection_reason(quality, settings=None):
    if settings is None:
        from Backend.helper.settings_manager import SettingsManager
        settings = SettingsManager.current()
    if not quality or str(quality).lower() in ("unknown", "n/a", "none", "hd"):
        return None if settings.allow_unknown_resolution else "No resolution in the file name or caption"
    quality = str(quality).lower().replace("i", "p")
    if quality in ("4k", "uhd"):
        quality = "2160p"
    category = quality if quality in RESOLUTIONS else "other"
    if category not in settings.ingestion_resolutions:
        return f"{quality} is excluded by the ingestion resolution settings"
    return None
