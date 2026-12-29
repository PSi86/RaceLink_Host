"""Where the groups stand on the lap, and which group ids a track effect names.

A node knows only its own group id. For an effect on a part of the lap the host
looks up which groups stand there and sends ranges of group ids
(``OPC_TRACK_FX``); a node plays the effect when its id lies in a range.

If the groups are numbered in the order pilots pass them, one range is enough.
With any other order the effect is still right and only takes more packets.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

#: Group ids a range may name. 0 is Unconfigured, 255 addresses all groups.
GROUP_ID_MIN = 1
GROUP_ID_MAX = 254


def lap_positions(entries: Mapping[int, Optional[float]]) -> Dict[int, float]:
    """Position of every group on the track, in percent of the lap.

    ``entries`` maps group ids to the configured position or ``None``. If at
    least one group has a position, only those with one belong to the track
    (the others are pit lights and the like). Without any, all groups count as
    evenly spaced in the order of their ids.
    """
    placed = {int(gid): float(pct) for gid, pct in entries.items() if pct is not None}
    if placed:
        return placed
    order = sorted(int(gid) for gid in entries)
    return {gid: 100.0 * i / len(order) for i, gid in enumerate(order)}


def groups_between(positions: Mapping[int, float], start: float, end: float) -> Set[int]:
    """Groups a pilot passes between two lap positions (percent).

    ``start`` is excluded and ``end`` included, so successive ranges cover
    every gate exactly once. ``end < start`` crosses start/finish, and a span
    of 100 or more covers the whole lap.
    """
    span = end - start
    if span < 0:
        span %= 100.0
    if span == 0:
        return set()
    # Distance from start, in (0, 100]: a gate at start itself is one lap away.
    return {
        gid for gid, pos in positions.items()
        if ((pos - start) % 100.0 or 100.0) <= span
    }


def group_runs(lit: Iterable[int], dark: Iterable[int]) -> List[Tuple[int, int]]:
    """Smallest set of ``(first, last)`` ranges that covers ``lit`` but no ``dark`` id.

    ``first > last`` wraps past 254 back to 1. Ids in neither set are not in
    use on this network and may lie inside a range.
    """
    lit_ids = {int(g) for g in lit}
    for gid in lit_ids:
        if not GROUP_ID_MIN <= gid <= GROUP_ID_MAX:
            raise ValueError(f"group id {gid} cannot be part of a range")
    dark_ids = {int(g) for g in dark} - lit_ids
    if not lit_ids:
        return []
    if not dark_ids:
        return [(min(lit_ids), max(lit_ids))]

    ids = sorted(lit_ids | dark_ids)
    # Start behind a dark id, so that no run is cut at the end of the list.
    cut = ids.index(min(dark_ids)) + 1
    runs: List[Tuple[int, int]] = []
    in_run = False
    for gid in ids[cut:] + ids[:cut]:
        if gid in lit_ids:
            runs[-1:] = [(runs[-1][0], gid)] if in_run else runs[-1:] + [(gid, gid)]
        in_run = gid in lit_ids
    return sorted(runs)
