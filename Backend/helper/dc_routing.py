"""DC-aware bot ranking: the file's DC first, then nearby DCs, then the rest.

A bot whose home DC differs from the file's can still stream it, so this is a
preference and never a hard filter.
"""

#----- Data centres in the same location: 1+3 (Miami), 2+4 (Amsterdam), 5 (Singapore)
_NEARBY = {1: {3}, 3: {1}, 2: {4}, 4: {2}, 5: {2, 4}}


def dc_tier(bot_dc, file_dc) -> int:
    if not file_dc:
        return 0
    if bot_dc == file_dc:
        return 0
    return 1 if bot_dc in _NEARBY.get(file_dc, ()) else 2


def rank_clients(candidates, file_dc, client_dc_map, work_loads, client_failures, rotation=0) -> list:
    """Best bot first. Equal bots take turns, driven by ``rotation``."""
    ordered = sorted(candidates)
    if ordered:
        shift = rotation % len(ordered)
        ordered = ordered[shift:] + ordered[:shift]

    def score(index):
        # DC affinity is the first preference; within that DC always choose
        # the least-loaded/healthiest client instead of allowing load on one
        # bot to push selection to a less-local DC prematurely.
        load = work_loads.get(index, 0) + 3 * client_failures.get(index, 0)
        return dc_tier(client_dc_map.get(index), file_dc), load

    return sorted(ordered, key=score)  # stable, so the rotation breaks ties
