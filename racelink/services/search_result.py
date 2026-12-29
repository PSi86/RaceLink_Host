"""What a search for devices has found out, one entry per device that answered."""

from __future__ import annotations

import logging
import time
from typing import Any, Collection, Mapping

from ..transport import LP
from . import rf_timing

logger = logging.getLogger(__name__)

#: The device was and is in the group it has reported.
UNCHANGED = "unchanged"
#: The host did not know the device, or had no group for it, and now shows it
#: in the group it has reported.
JOINED = "joined"
#: The device was sent another number than the one it has reported, and has
#: confirmed it.
SET = "set"
#: As above, but there was no confirmation. The number is sent again when the
#: device answers next.
NOT_CONFIRMED = "not_confirmed"
#: The device has another number than its group here, and nobody has told it yet.
NOT_SENT = "not_sent"
#: No group has the number the device has reported. Nothing was changed.
NO_SUCH_GROUP = "no_such_group"


def groups_before(controller) -> dict[str, int]:
    """The known devices with their group, to be taken before the search."""
    return {
        str(dev.addr).upper(): int(dev.groupId)
        for dev in controller.device_repository.list()
    }


def describe_answers(
    controller, before: Mapping[str, int], answers: Mapping[str, int], since: float,
    left_out: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Say for every answer what the device had reported and what has become of it.

    ``answers`` maps the MAC to the number the device has reported, ``since``
    is the time the search began, ``left_out`` are the devices that were not put
    into the group asked for, because they are in another network. Waits for the groups that are being sent
    because of the search, so that the result says what has happened, not what
    is intended.
    """
    deadline = time.monotonic() + rf_timing.GROUP_RESTORE_WAIT_S
    rows = []
    for mac, reported in answers.items():
        dev = controller.getDeviceFromAddress(mac)
        if dev is None:
            logger.warning("search: %s has answered but is not in the device list", mac)
            continue
        addr = str(dev.addr).upper()
        controller.gateway_service.wait_for_auto_restore(
            addr, max(0.0, deadline - time.monotonic()),
        )
        rows.append({
            "addr": addr,
            "name": dev.name,
            "network_id": dev.network_id,
            "known": addr in before,
            "reported": int(reported),
            "group_before": before.get(addr),
            "group": int(dev.groupId),
            "outcome": _outcome(dev, int(reported), before.get(addr), since),
            "left_out": addr in left_out,
        })
    return sorted(rows, key=lambda row: (row["group"], str(row["name"])))


def search_summary(rows: list[dict[str, Any]]) -> str:
    text = f"{len(rows)} device{'s' if len(rows) != 1 else ''} answered"
    left_out = sum(row["left_out"] for row in rows)
    if left_out and left_out == len(rows) and len({row["network_id"] for row in rows}) > 1:
        return f"{text} from several networks, the group can only be in one"
    if left_out:
        return f"{text}, {left_out} {'is' if left_out == 1 else 'are'} in another network than the group"
    return text


def _outcome(dev, reported: int, group_before, since: float) -> str:
    if dev.foreign_group is not None and not dev.group_pending:
        return NO_SUCH_GROUP
    if dev.group_pending:
        return NOT_CONFIRMED
    ack = dev.last_ack
    if (
        ack.get("ok") and float(ack.get("ts") or 0) >= since
        and int(ack.get("opcode") or 0) & 0x7F == int(LP.OPC_SET_GROUP)
        and int(dev.groupId) != reported
    ):
        return SET
    if int(dev.groupId) != reported:
        # From here on it counts as not told, so that it gets the number with
        # its next answer.
        dev.group_pending = True
        return NOT_SENT
    return UNCHANGED if group_before == reported else JOINED
