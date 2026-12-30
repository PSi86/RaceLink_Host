"""Which release a node or a gateway has, and whether it fits this host.

The first two numbers of a release are the same in all RaceLink repositories, so
two parts fit together if these are equal. The third one does not matter here. A
node reports the first two in one byte, a gateway all three.
"""

from __future__ import annotations

import re

from .. import racelink_proto_auto as LP
from .._version import VERSION

#: Fits this host, or made for an older or a newer one, or nothing reported yet.
OK, OLDER, NEWER, UNKNOWN = "ok", "older", "newer", "unknown"


def host_release() -> tuple[int, int]:
    match = re.match(r"(\d+)\.(\d+)", VERSION)
    if match is None:
        raise ValueError(f"not a release version: {VERSION}")
    return int(match[1]), int(match[2])


def pack_release(first: int, second: int) -> int:
    """``release_byte()`` of racelink_proto.h."""
    return first << LP.RELEASE_MINOR_BITS | second


def describe_node(byte: int | None) -> tuple[str | None, str]:
    """``("1.0", "ok")`` from the byte a node reports. 0: it has not yet."""
    if not byte:
        return None, UNKNOWN
    return _describe((byte >> LP.RELEASE_MINOR_BITS, byte & (1 << LP.RELEASE_MINOR_BITS) - 1))


def describe_gateway(version: tuple[int, ...] | None) -> tuple[str | None, str]:
    """``("1.0.0", "ok")`` from what a gateway reports.

    ``None``: it has not yet. Empty: its report came without a version, which is
    what gateways before 1.0.0 do.
    """
    if version is None:
        return None, UNKNOWN
    return _describe(tuple(version))


def _describe(version: tuple[int, ...]) -> tuple[str | None, str]:
    # Before 1.0.0 each repository counted on its own and nodes sent another
    # number here, so there is nothing to show or to compare.
    if not version or version[0] == 0:
        return None, OLDER
    host = host_release()
    fit = OK if version[:2] == host else OLDER if version[:2] < host else NEWER
    return ".".join(map(str, version)), fit
