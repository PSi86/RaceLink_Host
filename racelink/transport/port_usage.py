"""Which serial ports are open already.

The host finds its gateways by writing a question into every USB port. A port
that something else has open must not get it: beside a gateway there may be a
RotorHazard receiver, and the bytes would land in the middle of its traffic.
The answers would be lost as well, because two readers share them.

A lock does not help here. It only keeps out programs that ask for it, and
RotorHazard does not. So look at who has the device open. On Windows this is
not needed, a port can be opened only once there.
"""

from __future__ import annotations

import logging
import os
from typing import Iterator, Optional

logger = logging.getLogger("racelink_transport")

_PROC = "/proc"

# Device -> process, for the ports the last search has left alone.
_left_alone: dict[str, int] = {}


def _processes() -> list[int]:
    """All processes, this one first: as a plugin the host is part of RotorHazard."""
    try:
        others = [int(name) for name in os.listdir(_PROC) if name.isdigit()]
    except OSError:
        return []  # not Linux
    own = os.getpid()
    return [own, *(pid for pid in others if pid != own)]


def _open_files(pid: int) -> Iterator[str]:
    folder = f"{_PROC}/{pid}/fd"
    try:
        numbers = os.listdir(folder)
    except OSError:
        return  # has ended, or belongs to another user
    for number in numbers:
        try:
            yield os.readlink(f"{folder}/{number}")
        except OSError:
            continue  # closed in the meantime


def port_holder(device: str) -> Optional[int]:
    """Return the process that has the port open, ``None`` if there is none.

    Programs of other users cannot be seen, unless the host runs as root.
    """
    processes = _processes()
    if not processes:
        return None
    target = os.path.realpath(device)
    for pid in processes:
        if target in _open_files(pid):
            return pid
    return None


def leave_alone(device: str) -> bool:
    """Tell whether a search has to skip this port, and say so once in the log."""
    pid = port_holder(device)
    if pid is None:
        _left_alone.pop(device, None)
        return False
    if _left_alone.get(device) != pid:
        _left_alone[device] = pid
        logger.info(
            "Port %s is in use by %s, not searched for a RaceLink gateway",
            device, "this program" if pid == os.getpid() else f"process {pid}",
        )
    return True


def ports_left_alone() -> list[str]:
    """Return the ports that the last search has skipped."""
    return sorted(_left_alone)


def forget_except(present: set[str]) -> None:
    """Drop the ports that have been unplugged since."""
    for device in set(_left_alone) - present:
        _left_alone.pop(device, None)
