"""Group numbers: which are taken, and what happens to them on a change.

A group's number is its position in the group list, and it is what goes out on
the radio: a node reacts to messages for the number it was given. Offset
effects calculate the delay from it. So a number must not move on its own.

* Deleting a group leaves a gap (:meth:`RL_DeviceGroup.gap`). All other groups
  keep their number, and the nodes in them need no message.
* A gap is not filled by the next new group. A node that was out of reach while
  its group was deleted would otherwise react to the new one.
* Numbers change only when the operator applies a new layout
  (:func:`plan_layout`, :func:`apply_layout`).
* A scene step whose group is deleted gets 0 in its place, and ``deleted`` in
  its target says so (:func:`live_target`). Without the mark, 0 is a target the
  operator has chosen: the nodes that are in no group.
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from .models import RL_DeviceGroup

#: 0 means "no group" and 255 addresses every node.
GROUP_NUMBER_MAX = 254

#: Names the host gives a meaning of its own. A group with one of them would
#: vanish from the list, and be dropped when the state is loaded.
RESERVED_GROUP_NAMES = frozenset({"unconfigured", "all wled nodes", "all wled devices"})


class GroupLayoutError(ValueError):
    """The requested change of the groups is not possible."""


def is_gap(group: Any) -> bool:
    return bool(getattr(group, "deleted", False))


def group_exists(groups: Sequence[Any], number: Any) -> bool:
    """True for "no group" (0) and for the number of a group that is there."""
    try:
        gid = int(number)
    except (TypeError, ValueError):
        return False
    if gid == 0:
        return True
    return 0 < gid < len(groups) and not is_gap(groups[gid])


def live_target(target: Any) -> Any:
    """The target of a scene step without its deleted groups.

    ``None`` when no group is left: such a step sends nothing. "All except a
    deleted group" is everybody.
    """
    if not isinstance(target, Mapping) or not target.get("deleted"):
        return target
    value = [g for g in target.get("value") or () if g != 0]
    if not value and target.get("kind") == "groups":
        return None
    return {"kind": target.get("kind"), "value": value}


def check_group_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        raise GroupLayoutError("name required")
    if text.lower() in RESERVED_GROUP_NAMES:
        raise GroupLayoutError(f'"{text}" is reserved, choose another name')
    return text


def check_free_number(groups: Sequence[Any]) -> None:
    if len(groups) > GROUP_NUMBER_MAX:
        raise GroupLayoutError(
            f"no free group number, {GROUP_NUMBER_MAX} is the last one. "
            'Close the gaps in "Manage groups" first.'
        )


def append_group(groups: list, group: Any) -> int:
    """Add a group behind the last number and return its number."""
    check_free_number(groups)
    groups.append(group)
    return len(groups) - 1


def layout_revision(groups: Iterable[Any]) -> str:
    """Changes whenever a number stands for another group than before.

    A page sends back the revision it was working with, so a change that was
    made elsewhere in the meantime is noticed instead of being mixed up.
    """
    rows = [
        [str(getattr(g, "name", "")), bool(getattr(g, "static_group", 0)), is_gap(g)]
        for g in groups
    ]
    return format(zlib.crc32(json.dumps(rows).encode("utf-8")), "08x")


@dataclass
class LayoutPlan:
    #: The new list, gaps included.
    groups: list = field(default_factory=list)
    #: old number -> new number, only where it changes. Deleted groups: 0.
    mapping: dict[int, int] = field(default_factory=dict)
    deleted: list[int] = field(default_factory=list)


def plan_layout(
    groups: Sequence[Any],
    order: Sequence[Optional[int]],
    delete: Iterable[int] = (),
) -> LayoutPlan:
    """Check a new layout and work out what it means for each number.

    ``order[n]`` is the present number of the group that shall have number
    ``n``, or ``None`` for a gap. Every group has to appear exactly once,
    either there or in ``delete``. Changes nothing.
    """
    def name_of(gid: int) -> str:
        return str(getattr(groups[gid], "name", "") or f"Group {gid}")

    slots = [None if g is None else int(g) for g in order]
    gone = sorted({int(g) for g in delete})
    static = [i for i, g in enumerate(groups) if i == 0 or getattr(g, "static_group", 0)]

    for gid in gone:
        if gid in static:
            raise GroupLayoutError("static group")
        if not group_exists(groups, gid):
            raise GroupLayoutError(f"unknown group {gid}")

    # Static groups are not offered for sorting; the page does not even list
    # all of them. They keep their number whether they are named or not.
    for gid in static:
        slots.extend([None] * (gid + 1 - len(slots)))
        if slots[gid] is None and gid not in slots:
            slots[gid] = gid
        if slots[gid] != gid:
            raise GroupLayoutError(f'"{name_of(gid)}" must keep number {gid}')

    if len(slots) > GROUP_NUMBER_MAX + 1:
        raise GroupLayoutError(f"{GROUP_NUMBER_MAX} is the last group number")

    named = [g for g in slots if g is not None]
    for gid in named:
        if gid in gone:
            raise GroupLayoutError(f'"{name_of(gid)}" is to be deleted and kept')
        if not group_exists(groups, gid):
            raise GroupLayoutError(f"unknown group {gid}")
    if len(set(named)) != len(named):
        raise GroupLayoutError("a group appears twice")
    missing = [
        i for i, g in enumerate(groups)
        if not is_gap(g) and i not in named and i not in gone
    ]
    if missing:
        raise GroupLayoutError(
            "missing: " + ", ".join(f'{i} "{name_of(i)}"' for i in missing)
        )

    mapping = {old: new for new, old in enumerate(slots) if old is not None and old != new}
    mapping.update({gid: 0 for gid in gone})
    return LayoutPlan(
        groups=[RL_DeviceGroup.gap() if g is None else groups[g] for g in slots],
        mapping=mapping,
        deleted=gone,
    )


def plan_delete(groups: Sequence[Any], number: int) -> LayoutPlan:
    """Delete one group, leave a gap."""
    order = [
        None if i == number or is_gap(g) else i for i, g in enumerate(groups)
    ]
    return plan_layout(groups, order, [number])


def reclaim_numbers(devices: Iterable[Any], groups: Sequence[Any]) -> list:
    """Take numbers that a group has now away from nodes that are not in it.

    Such a node brought the number along when no group had it
    (``RL_Device.foreign_group``). Left alone it would react to the new group
    without being listed there. Returns the devices concerned, marked as not
    told yet.
    """
    affected = []
    for device in devices:
        number = getattr(device, "foreign_group", None)
        if number and device.groupId == 0 and group_exists(groups, number):
            device.group_pending = True
            affected.append(device)
    return affected


def apply_layout(groups: list, devices: Iterable[Any], plan: LayoutPlan) -> list:
    """Make ``plan`` the current state. Returns the devices to be told a number.

    They are marked as not told yet (``group_pending``); sending the new number
    is up to the caller.
    """
    affected = []
    before = list(groups)
    groups[:] = plan.groups
    devices = list(devices)
    for device in devices:
        old = int(getattr(device, "groupId", 0) or 0)
        new = plan.mapping.get(old, old) if group_exists(before, old) else 0
        if new != old:
            device.move_to_group(new)
            affected.append(device)
    affected += [d for d in reclaim_numbers(devices, groups) if d not in affected]
    return affected
