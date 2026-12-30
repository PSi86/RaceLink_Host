"""Startblock-specific payload assembly and dispatch.

Builds the binary startblock-program payload (versioned by
``_STARTBLOCK_VER``) from the WebUI form, hands it to
:class:`StreamService` for the per-device fragmentation, and
records the outcome in the device's specials state.

Public API:

* ``send_startblock_control(target_device=None, target_group=None,
  params=..., networks=None) -> dict`` — entry-point used by the WebUI
  Specials path, the scene runner's ``startblock`` action
  kind and the event action of the RotorHazard plugin.

Notes:

* The start block shows A to Z, digits and a few signs only.
  ``sanitize_pilot_name`` turns other letters into these: umlauts
  are spelled out, the rest loses its accents.
* ``problem`` in the returned details says what did not arrive.
  Every place that sends a control has to show it.
"""

from __future__ import annotations

import re
import time
import unicodedata

from ..domain import RL_Device, get_dev_type_info, state_scope
from ..transport import mac_last3_from_hex
from . import rf_timing

_STARTBLOCK_VER = 0x01
ALL_GROUPS = 255

# Letters that become something else than themselves without their marks. Written
# as escapes: tests/test_no_german_in_ui.py takes the letters for German text.
_SPELLED_OUT = str.maketrans({
    "\u00c4": "AE", "\u00d6": "OE", "\u00dc": "UE", "\u1e9e": "SS",  # German; upper() spells out the small sharp s
    "\u00c6": "AE", "\u0152": "OE", "\u00d8": "O", "\u0141": "L", "\u0110": "D", "\u00de": "TH",
})

_ALLOWED_NAME_RE = re.compile(r"[^A-Z0-9 _\-\.\+]", re.IGNORECASE)


def sanitize_pilot_name(name: str, max_len: int = 32) -> str:
    """The name in the letters the start block can show: A to Z, digits, ``_-.+``."""
    if not name:
        return ""
    # Composed first: an o with two separate dots is the same letter.
    name = unicodedata.normalize("NFC", name).upper().translate(_SPELLED_OUT)
    # Any other letter loses its marks.
    name = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    name = _ALLOWED_NAME_RE.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:max_len] if max_len > 0 else name


def encode_channel_fixed2(label: str) -> bytes:
    normalized = (label or "").strip().upper()
    return (normalized + "--")[:2].encode("ascii", errors="replace")


def build_startblock_payload_v1(
    slot: int,
    channel_label: str,
    pilot_name: str,
    max_name_len: int = 32,
    name_encoding: str = "ascii",
) -> bytes:
    slot_b = max(0, min(255, int(slot)))
    chan2 = encode_channel_fixed2(channel_label)
    clean_name = sanitize_pilot_name(pilot_name, max_len=max_name_len)

    if name_encoding.lower() == "utf-8":
        name_bytes = clean_name.encode("utf-8", errors="replace")
    else:
        name_bytes = clean_name.encode("ascii", errors="replace")

    if len(name_bytes) > 255:
        name_bytes = name_bytes[:255]

    out = bytearray()
    out.append(_STARTBLOCK_VER)
    out.append(slot_b)
    out.extend(chan2)
    out.append(len(name_bytes))
    out.extend(name_bytes)
    return bytes(out)


def _control_problem(result: dict) -> str | None:
    if result.get("error"):
        return str(result["error"])
    if not result["sent"]:
        return "there is no start block"
    missed = [
        f"from {block['name']} for slot{'s' if len(block['slots']) > 1 else ''} {', '.join(map(str, block['slots']))}"
        for block in result["unconfirmed"]
    ]
    return f"no confirmation {', '.join(missed)}" if missed else None


class StartblockService:
    def __init__(self, controller, stream_service):
        self.controller = controller
        self.stream_service = stream_service

    def send_startblock_config(self, *, target_device=None, target_group=None, params=None):
        if target_group is not None:
            return False
        if not target_device or not self.controller._require_transport("sendStartblockConfig"):
            return False

        params = params or {}
        slots = int(params.get("startblock_slots", 1))
        first_slot = int(params.get("startblock_first_slot", 1))
        recv3 = mac_last3_from_hex(target_device.addr)
        if not recv3:
            return False

        ok_slots = self.controller.sendConfig(option=0x8C, data0=slots, recv3=recv3, wait_for_ack=True)
        if not ok_slots:
            return False
        ok_first = self.controller.sendConfig(option=0x8D, data0=first_slot, recv3=recv3, wait_for_ack=True)
        if not ok_first:
            return False

        target_device.specials["startblock_slots"] = slots & 0xFF
        target_device.specials["startblock_first_slot"] = first_slot & 0xFF
        try:
            self.controller.save_to_db(
                {"manual": True}, scopes={state_scope.DEVICE_SPECIALS}
            )
        except Exception:
            # swallow-ok: best-effort fallback; caller proceeds with safe default
            pass
        return True

    def is_startblock_device(self, dev: RL_Device) -> bool:
        try:
            type_id = getattr(dev, "caps", getattr(dev, "dev_type", 0))
            info = get_dev_type_info(type_id)
            return bool(info.get("STARTBLOCK"))
        except Exception:
            # swallow-ok: best-effort fallback; caller proceeds with safe default
            return False

    def iter_startblock_devices(self, *, target_device=None, target_group=None) -> list[RL_Device]:
        if target_device is not None:
            return [target_device] if self.is_startblock_device(target_device) else []

        if target_group is not None and int(target_group) != ALL_GROUPS:
            gid = int(target_group)
            return [
                dev
                for dev in self.controller.device_repository.list()
                if self.is_startblock_device(dev) and int(getattr(dev, "groupId", 0) or 0) == gid
            ]

        return [
            dev
            for dev in self.controller.device_repository.list()
            if self.is_startblock_device(dev)
        ]

    def get_current_heat_slot_list(self):
        runtime = getattr(self.controller, "_host_api", None)
        source = getattr(runtime, "event_source", None)
        if source:
            return source.get_current_heat_slot_list()
        return []

    def normalize_slot_list(self, slot_list):
        out = []
        for item in (slot_list or []):
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                out.append((int(item[0]), str(item[1] or ""), str(item[2] or "--")))
            elif isinstance(item, dict):
                out.append(
                    (
                        int(item.get("slot", 0)),
                        str(item.get("callsign", "") or ""),
                        str(item.get("racechannel", "--") or "--"),
                    )
                )
        return out

    def _build_device_slot_mapping(self, devices):
        slot_to_dev = {}
        dev_ranges = []
        for dev in devices:
            try:
                slot_count = int(dev.specials["startblock_slots"])
                first_slot = int(dev.specials["startblock_first_slot"])
            except Exception:
                # swallow-ok: best-effort fallback; caller proceeds with safe default
                slot_count = 8
                first_slot = 1

            slot_count = max(1, min(8, slot_count))
            first_slot = max(1, min(8, first_slot))
            last_slot = min(8, first_slot + slot_count - 1)
            dev_ranges.append((dev, first_slot, last_slot))

            for slot in range(first_slot, last_slot + 1):
                slot_to_dev.setdefault(slot, dev)

        return slot_to_dev, dev_ranges

    @staticmethod
    def _unconfirmed(silent: dict, not_awaited: dict) -> list[dict]:
        """The start blocks that have not confirmed, each with its slots.

        Both parameters are pairs of start block and slots by address. A stream
        waits only for the start blocks that are online, if there are any. One
        that is back all the same answers a moment later, and is online then.
        """
        until = time.monotonic() + rf_timing.COLLECT_IDLE_TIMEOUT_S
        while any(not dev.link_online for dev, _slots in not_awaited.values()) and time.monotonic() < until:
            time.sleep(0.05)
        for addr, (dev, slots) in not_awaited.items():
            if not dev.link_online:
                silent.setdefault(addr, (dev, []))[1].extend(slots)
        return [
            {"device": addr, "name": str(dev.name or addr), "slots": sorted(slots)}
            for addr, (dev, slots) in silent.items()
        ]

    def send_startblock_control(self, *, target_device=None, target_group=None, params=None, networks=None):
        """Show the pilots on the start blocks of a device, a group, or on all.

        Group 255 are all start blocks. ``networks`` limits them to those of
        these networks.

        ``{}`` without a gateway. Otherwise the details, and ``problem``: why it
        has not arrived everywhere, in words for the operator, or ``None``.
        """
        result = self._send_control(
            target_device=target_device, target_group=target_group, params=params, networks=networks)
        return {**result, "problem": _control_problem(result)} if result else result

    def _send_control(self, *, target_device, target_group, params, networks):
        if not self.controller._require_transport("sendStartblockControl"):
            return {}

        params = params or {}
        use_heat = params.get("startblock_use_current_heat")
        if use_heat is None:
            use_heat = True

        if use_heat:
            slot_list = self.get_current_heat_slot_list()
        else:
            slot_list = self.normalize_slot_list(params.get("startblock_slot_list") or [])

        slot_map = {int(slot): (callsign or "", racechannel or "--") for (slot, callsign, racechannel) in slot_list}
        slots_0based = [(slot, *slot_map.get(slot, ("", "--"))) for slot in range(8)]

        if target_group is not None:
            group_id = int(target_group)
            # Only stream the slots actually covered by a startblock device in
            # this group — derive the covered slot set from each device's
            # "Number of slots" / "First slot" config (specials), exactly like
            # the unicast path's ``_build_device_slot_mapping`` below. Avoids
            # blindly streaming all 8 slots when the group's devices cover
            # fewer (a single offline member used to make every wasted slot
            # cost a full retry budget). A device with no specials defaults to
            # all 8 slots, so the historical behaviour is preserved for an
            # unconfigured startblock; a group with no startblock device sends
            # nothing.
            devices = self.iter_startblock_devices(target_group=group_id)
            if networks is not None:
                devices = [dev for dev in devices if not dev.network_id or str(dev.network_id) in networks]
            _slot_to_dev, dev_ranges = self._build_device_slot_mapping(devices)
            # Devices covering each slot. Unlike ``slot_to_dev`` (first owner
            # only), this keeps EVERY startblock device whose configured range
            # includes the slot — a group broadcast of a slot is acted on by
            # all of them, so they are exactly the devices we expect to ACK.
            slot_to_devs: dict[int, list] = {}
            for dev, first_slot, last_slot in dev_ranges:
                for slot in range(first_slot, last_slot + 1):
                    slot_to_devs.setdefault(slot, []).append(dev)
            sent = []
            silent: dict[str, tuple[RL_Device, list[int]]] = {}
            not_awaited: dict[str, tuple[RL_Device, list[int]]] = {}
            # First the slots of the start blocks that are online: the host waits
            # for the answer of one that is off, and the others need not.
            shown = [slot for slot in slots_0based if slot[0] + 1 in slot_to_devs]
            shown.sort(key=lambda slot: not any(dev.link_online for dev in slot_to_devs[slot[0] + 1]))
            for slot0, callsign, racechannel in shown:
                slot1 = slot0 + 1
                covering = slot_to_devs[slot1]
                payload = build_startblock_payload_v1(slot1, racechannel, callsign)
                # Broadcast each slot to the group (ONE packet reaches every
                # device that covers it — N redundant unicasts would be wrong
                # when several devices share a slot range). The ACK-expectation
                # is scoped to just the startblock devices covering this slot,
                # so a non-startblock node sharing the group is never awaited.
                outcome = self.stream_service.send_stream(
                    payload, groupId=group_id, expected_devices=covering,
                )
                sent.append({"slot": slot1, "result": outcome})
                quiet = outcome.get("silent", [dev.addr for dev in covering])
                for dev in covering:
                    if dev.addr in quiet:
                        silent.setdefault(dev.addr, (dev, []))[1].append(slot1)
                    elif outcome["expected"] < len(covering) and not dev.link_online:
                        not_awaited.setdefault(dev.addr, (dev, []))[1].append(slot1)
            return {
                "mode": "group",
                "groupId": group_id,
                "devices": [
                    {"device": getattr(dev, "addr", None), "first": first_slot, "last": last_slot}
                    for (dev, first_slot, last_slot) in dev_ranges
                ],
                "sent": sent,
                "unconfirmed": self._unconfirmed(silent, not_awaited),
            }

        if target_device is not None:
            if not self.is_startblock_device(target_device):
                return {"error": "targetDevice has no STARTBLOCK capability"}
            devices = [target_device]
        else:
            devices = self.iter_startblock_devices()

        if not devices:
            return {"mode": "unicast", "sent": []}

        slot_to_dev, dev_ranges = self._build_device_slot_mapping(devices)
        sent = []
        silent = {}
        for slot0, callsign, racechannel in slots_0based:
            slot1 = slot0 + 1
            dev = slot_to_dev.get(slot1)
            if dev is None:
                continue

            payload = build_startblock_payload_v1(slot1, racechannel, callsign)
            outcome = self.stream_service.send_stream(payload, device=dev)
            sent.append(
                {
                    "slot": slot1,
                    "device": dev.addr,
                    "result": outcome,
                }
            )
            if outcome.get("silent", True):
                silent.setdefault(dev.addr, (dev, []))[1].append(slot1)

        return {
            "mode": "unicast",
            "devices": [
                {
                    "device": dev.addr,
                    "first": first_slot,
                    "last": last_slot,
                }
                for (dev, first_slot, last_slot) in dev_ranges
            ],
            "sent": sent,
            "unconfirmed": self._unconfirmed(silent, {}),
        }
