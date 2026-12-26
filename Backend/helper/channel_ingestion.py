"""Persistent per-AUTH-channel live-ingestion switches."""

from Backend.helper.settings_manager import SettingsManager

_db = None
_disabled_channels: set[str] = set()


def _channel_id(value) -> str:
    return str(value or "").strip()


async def initialize(db) -> None:
    """Load persisted disabled channels after the tracking database is connected."""
    global _db, _disabled_channels
    _db = db
    doc = await db.dbs["tracking"]["ingestion_state"].find_one({"_id": "control"}) or {}
    _disabled_channels = {_channel_id(value) for value in doc.get("disabled_channels", []) if _channel_id(value)}


def live_ingestion_enabled(chat_id) -> bool:
    """Return whether live updates should be processed for an AUTH channel."""
    channel = _channel_id(chat_id)
    if channel not in {_channel_id(value) for value in SettingsManager.current().auth_channels}:
        return True
    return channel not in _disabled_channels


async def channel_status() -> dict:
    settings = SettingsManager.current()
    titles = settings.channel_titles or {}
    return {
        "channels": [
            {
                "channel": _channel_id(channel),
                "title": str(titles.get(_channel_id(channel)) or _channel_id(channel)),
                "enabled": _channel_id(channel) not in _disabled_channels,
            }
            for channel in settings.auth_channels
        ]
    }


async def set_channel_enabled(channel, enabled: bool) -> dict:
    global _disabled_channels
    channel = _channel_id(channel)
    authorized = {_channel_id(value) for value in SettingsManager.current().auth_channels}
    if channel not in authorized:
        raise ValueError("Select an AUTH channel.")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false.")
    if _db is None:
        raise RuntimeError("Channel ingestion settings are not initialized.")

    disabled = set(_disabled_channels)
    if enabled:
        disabled.discard(channel)
    else:
        disabled.add(channel)
    await _db.dbs["tracking"]["ingestion_state"].update_one(
        {"_id": "control"},
        {"$set": {"disabled_channels": sorted(disabled)}},
        upsert=True,
    )
    _disabled_channels = disabled
    return await channel_status()
