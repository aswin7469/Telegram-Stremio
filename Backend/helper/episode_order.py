"""Episode numbering for range imports."""
import re

_LEADING_EPISODE = re.compile(r"^\s*(\d{1,5})(?:\s*[.\-_:)]\s*|\s+)(?=\S)")


def nonnegative_number(value):
    if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value).strip()):
        return None
    return int(value)


def leading_episode(*texts):
    """Prefer the message/caption, then the original filename; no guessed E1."""
    for text in texts:
        text = (text or "").lstrip("\ufeff\u200b\u200e\u200f \n\r\t")
        match = _LEADING_EPISODE.match(text)
        if match and int(match[1]) > 0:
            return int(match[1])
    raise ValueError(
        "No episode number at the start of the message or filename. Use a name such as 12. The Apothecary Diaries.mkv."
    )


def episode_mode(value, default="fixed"):
    mode = str(value or default)
    if mode not in ("fixed", "order", "filename"):
        raise ValueError("Episode detection must be fixed, order or filename.")
    return mode


def next_episode(doc, season):
    def _same_season(value):
        try:
            return int(value) == int(season)
        except (TypeError, ValueError):
            return value == season

    numbers = []
    for current in (doc or {}).get("seasons", []) or []:
        if not _same_season(current.get("season_number")):
            continue
        for episode in current.get("episodes", []) or []:
            try:
                numbers.append(int(episode.get("episode_number") or 0))
            except (TypeError, ValueError):
                continue
    return max(numbers, default=0) + 1


def ordered_episodes(doc, season, stream_ids):
    """Retried links keep their episode; only new messages advance the count."""
    previous = {}
    for current in (doc or {}).get("seasons", []) or []:
        if nonnegative_number(current.get("season_number")) != season:
            continue
        for episode in current.get("episodes", []) or []:
            number = nonnegative_number(episode.get("episode_number"))
            if number is not None:
                for quality in episode.get("telegram") or []:
                    if quality.get("id"):
                        previous[quality["id"]] = number
    number = next_episode(doc, season)
    result = []
    for stream_id in stream_ids:
        if stream_id not in previous:
            previous[stream_id] = number
            number += 1
        result.append(previous[stream_id])
    return result
