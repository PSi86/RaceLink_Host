"""Global fade: dims whole groups to a share of their brightness.

A fade is a scene step with a target of its own: all groups, only some, or all
except some. The nodes hold the level, nothing on the host remembers it (see
``P_FadeHead`` in ``racelink_proto.h``). This module has the parts that need
neither a radio nor a repository:

* :func:`fade_messages` -- how a group list is split into messages,
* :func:`nobody_left` -- the check for an "all except" that spares everybody,
* :func:`scene_notes` -- what a scene does to its own fades, told in advance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .. import racelink_proto_auto as LP
from .group_numbers import live_target
from .offset_formula import evaluate_offset_ms

LEVEL_PCT_MAX = 100
DURATION_MS_MAX = 60_000

# Every fade goes out this often. It has no answer, and a node that misses it
# keeps its light until the next colour.
REPEATS = 3

# Group 0 holds nodes nobody has assigned yet.
UNCONFIGURED = 0

# Steps closer together than this are not worth a warning: the estimate of how
# long the steps before take is not more exact.
_TOLERANCE_MS = 100

_COLOUR_KINDS = ("rl_preset", "rl_effect", "wled_preset")


def level_to_byte(percent: float) -> int:
    """0..100 % as 0..255. Everything above 0 % stays visible."""
    if percent <= 0:
        return 0
    return max(1, min(255, round(percent * 255 / LEVEL_PCT_MAX)))


def fade_messages(only: bool, groups: Iterable[int], present: Iterable[int]) -> List[Tuple[bool, Tuple[int, ...]]]:
    """Split a group list into messages ``(only, groups)`` for one network.

    ``present`` are the groups that have nodes there. They are needed when the
    exceptions do not fit into one message: several "all except" messages would
    contradict each other, so the others are listed instead.
    """
    wanted = sorted(set(groups))
    size = LP.FADE_MAX_GROUPS
    if not only:
        if len(wanted) <= size:
            return [(False, tuple(wanted))]
        wanted = sorted(set(present) - set(wanted))
    return [(True, tuple(wanted[i:i + size])) for i in range(0, len(wanted), size)]


def nobody_left(target: Mapping[str, Any], groups: Iterable[int]) -> bool:
    """True if "all except" spares every group there is."""
    if target.get("kind") != "except":
        return False
    others = {int(g) for g in groups} - {UNCONFIGURED}
    return bool(others) and others <= set(target.get("value") or ())


# ---- notes for the scene editor -----------------------------------------


@dataclass(frozen=True)
class _Fade:
    step: int
    level: int
    start_ms: float
    end_ms: float


def _seconds(ms: float) -> str:
    """Rounded up to a tenth, so that a suggested delay is long enough."""
    return f"{math.ceil(ms / 100 - 1e-6) / 10:g} s"


def _names(ids: Iterable[int], names: Mapping[int, str]) -> str:
    ids = sorted(ids)
    if len(ids) > 1 and set(ids) >= set(names):
        return "all groups"
    shown = [names.get(g) or f"group {g}" for g in ids[:3]]
    if len(ids) > len(shown):
        shown.append(f"{len(ids) - len(shown)} more")
    return ", ".join(shown)


def _offset_ms(offset: Mapping[str, Any], gid: int) -> float:
    """Offset of a group by the ``offset`` block of an Offset Group step."""
    if offset.get("mode") == "explicit":
        return float(next((e["offset_ms"] for e in offset.get("values") or () if e["id"] == gid), 0))
    return float(evaluate_offset_ms(offset, gid))


def scene_notes(
    actions: Sequence[Mapping[str, Any]],
    *,
    group_names: Mapping[int, str],
    step_ms: Sequence[float],
    group_of_device: Callable[[str], Optional[int]] = lambda _addr: None,
) -> List[Dict[str, Any]]:
    """Play the scene through and tell where its steps cut a fade short.

    ``step_ms`` is how long each step keeps the scene busy, as the cost
    estimate has it. Returns ``[{"index", "level", "text"}]`` with ``level``
    "warning" or "info" and ``index`` the step the note belongs to.
    """
    notes: List[Dict[str, Any]] = []
    fades: Dict[int, _Fade] = {}               # group -> its last fade
    armed: Dict[int, Tuple[bool, float]] = {}  # group -> (keeps the dimming, offset in ms)
    now = 0.0

    def _hit(target: Mapping[str, Any], everyone: Set[int]) -> Set[int]:
        target = live_target(target) or {}
        kind, value = target.get("kind"), target.get("value")
        if kind == "broadcast":
            return set(everyone)
        if kind == "groups":
            return set(value or ())
        if kind == "except":
            return everyone - set(value or ())
        gid = group_of_device(str(value or "")) if kind == "device" else None
        return set() if gid is None else {gid}

    def _colour(index: int, at: Mapping[int, float], *, whole_group: bool = True) -> None:
        """New colours reach the groups at these moments and end their dimming."""
        cut: Dict[_Fade, List[int]] = {}
        for gid in at:
            fade = fades.get(gid)
            if fade is not None and fade.end_ms - at[gid] > _TOLERANCE_MS:
                cut.setdefault(fade, []).append(gid)
            if whole_group:
                fades.pop(gid, None)
        for fade, gids in sorted(cut.items(), key=lambda item: item[0].step):
            when = min(at[gid] for gid in gids)
            notes.append({
                "index": index,
                "level": "warning",
                "text": f"Ends the fade of step {fade.step + 1} after {_seconds(when - fade.start_ms)}, "
                        f"before it is over ({_names(gids, group_names)}). "
                        f"A delay of {_seconds(fade.end_ms - when)} before this step lets it finish.",
            })

    def _effect(index: int, action: Mapping[str, Any], everyone: Set[int],
                offset: Mapping[str, Any]) -> None:
        target = action.get("target") or {}
        flags = action.get("flags_override") or {}
        hit, keeps = _hit(target, everyone), bool(flags.get("keep_dimming"))
        # A WLED preset cannot be armed, the node applies it at once.
        if flags.get("arm_on_sync") and action.get("kind") != "wled_preset":
            armed.update({gid: (keeps, _offset_ms(offset, gid)) for gid in hit})
        elif not keeps:
            _colour(index, dict.fromkeys(hit, now), whole_group=target.get("kind") != "device")

    for index, action in enumerate(actions):
        kind = action.get("kind")
        if kind == "fade":
            params = action.get("params") or {}
            fade = _Fade(index, int(params.get("level", 0)), now, now + float(params.get("duration_ms", 0)))
            fades.update(dict.fromkeys(_hit(action.get("target") or {}, set(group_names)), fade))
        elif kind in _COLOUR_KINDS:
            _effect(index, action, set(group_names), {})
        elif kind == "offset_group":
            for child in action.get("actions") or ():
                _effect(index, child, _hit(action.get("target") or {}, set(group_names)),
                        action.get("offset") or {})
        elif kind == "sync":
            _colour(index, {gid: now + wait for gid, (keeps, wait) in armed.items() if not keeps})
            armed.clear()
        now += float(step_ms[index]) if index < len(step_ms) else 0.0

    left: Dict[_Fade, List[int]] = {}
    for gid, fade in fades.items():
        if fade.level < LEVEL_PCT_MAX:
            left.setdefault(fade, []).append(gid)
    for fade, gids in sorted(left.items(), key=lambda item: item[0].step):
        notes.append({
            "index": fade.step,
            "level": "info",
            "text": f"Still at {fade.level} % when the scene is over: {_names(gids, group_names)}. "
                    "Their next colour ends that.",
        })
    return notes
