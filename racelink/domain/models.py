"""Domain models for RaceLink."""

from __future__ import annotations

import time
import uuid
from typing import Optional

from .device_types import RL_FLAG_POWER_ON
from .flags import RL_FLAG_ARM_ON_SYNC, RL_FLAG_DIMMED, RL_FLAG_OFFSET_MODE, RL_FLAGS_STATE_MASK

#: What a colour or a preset changes on a node. Neither has an answer, so only
#: the next status says what came of it.
LOOK = ("flags", "effectId", "brightness")
#: A node applies a colour with an offset at most this much later than reckoned.
LOOK_MARGIN_S = 0.2


def default_device_name(mac: str) -> str:
    """Default display name for a device, derived from its MAC.

    Shared between the IDENTIFY path (first appearance) and the
    rename-reset path (operator clears the name to revert to default).
    The format is ``"WLED <12 hex chars upper>"``; non-hex separators
    in ``mac`` (``:``, ``-``) are stripped before formatting.
    """
    cleaned = "".join(c for c in (mac or "") if c.isalnum()).upper()
    return f"WLED {cleaned[-12:]}"


class RL_Device:
    def __init__(
        self,
        addr: str,
        dev_type: int,
        name: str,
        groupId: int = 0,
        version: int = 0,
        caps: int = 0,
        voltage_mV: int = 0,
        node_rssi: int = 0,
        node_snr: int = 0,
        flags: int = RL_FLAG_POWER_ON,
        presetId: int = 1,
        brightness: int = 70,
        configByte: int = 0,
        effectId: int = 0,
        network_id: Optional[str] = None,
        last_known_rf_config: Optional[dict] = None,
    ):
        self.addr: str = addr
        self.dev_type: int = int(dev_type)
        self.name: str = name
        self.version: int = int(version)  # as the node reports it, see release.py
        self.caps: int = int(caps)
        self.groupId: int = int(groupId)
        # True while the node has not confirmed ``groupId``: the host has
        # changed it, and the node was switched off, out of reach, or has not
        # answered yet. Until then it reacts to its previous number. The host
        # sends the number again as soon as it hears from the node. Stored, so
        # that a restart of the host does not lose it.
        self.group_pending: bool = False
        # The number the node itself has, if no group here has it. Such a node
        # is in no group (``groupId`` 0) and is left alone: it was set up by
        # another host, or this host has lost its groups. ``None`` for all
        # other nodes. Stored, because the node keeps it until it restarts.
        self.foreign_group: Optional[int] = None
        # Multi-network attributes (Stage 2). ``network_id`` is the
        # stable UUID of the RL_Network this device is bound to;
        # ``None`` means "no network assigned yet" (will land in the
        # default network on the next persistence migration).
        # ``last_known_rf_config`` is the single-value snapshot of
        # the PHY settings the device reported on its last
        # IDENTIFY_REPLY / OPC_GET_RF_CONFIG reply — used by the
        # Setup-Change-Assistant (Stage 3+) for diff detection.
        self.network_id: Optional[str] = str(network_id) if network_id else None
        self.last_known_rf_config: Optional[dict] = (
            dict(last_known_rf_config) if isinstance(last_known_rf_config, dict) else None
        )
        # Set when a device announces itself on a gateway belonging to a
        # different network than the one it was recorded on. The host
        # follows the hardware — where the device actually transmits is
        # the truth — but that silently drops it out of its old group,
        # which is network-scoped. The note carries what changed so the
        # device list can say so instead of the group membership just
        # evaporating. Cleared when the operator re-groups the device.
        # Shape: ``{from_network_id, from_network_name, to_network_id,
        # to_network_name, left_group_id, left_group_name, ts}``.
        self.network_change_note: Optional[dict] = None

        # presetId: last preset we asked the device to load (set by send paths).
        # effectId: device's currently active segment mode (set by STATUS_REPLY;
        #          was carried in the same wire byte as presetId before the
        #          2026-04-25 rename, but the semantics differ).
        self.flags: int = int(flags) & RL_FLAGS_STATE_MASK
        # Those of LOOK that were sent since the node last reported them, or that
        # it has not reported at all since the host started. The page marks them.
        self.unconfirmed: list[str] = list(LOOK)
        # What an armed colour brings with the next SYNC, ``None`` if there is
        # none. Until ``look_settles_ts`` a status can still be from before it.
        self.armed_look: Optional[dict] = None
        self.look_settles_ts: float = 0.0
        # Whether a global fade dims the node, as its last status said. ``None``
        # after a message that may have changed it (services/dimming_watch.py).
        self.dimmed: Optional[bool] = False
        self.presetId: int = int(presetId) & 0xFF
        self.effectId: int = int(effectId) & 0xFF
        self.brightness: int = int(brightness) & 0xFF
        self.configByte: int = int(configByte) & 0xFF
        self.specials: dict[str, int] = {}

        self.voltage_mV: int = int(voltage_mV)
        self.node_rssi: int = int(node_rssi)
        self.node_snr: int = int(node_snr)

        self.host_rssi: int = 0
        self.host_snr: int = 0
        self.last_seen_ts = 0

        self.link_online = None  # type: Optional[bool]
        self.link_ts = 0.0
        self.link_error = None
        self.last_ack = {"ok": False, "opcode": None, "status": None, "seq": None, "ts": 0.0}

    def move_to_group(self, group_id: int) -> None:
        """Put the device into another group. The node does not know yet."""
        gid = int(group_id) & 0xFF
        if gid != self.groupId or self.foreign_group is not None:
            self.group_pending = True
        self.groupId = gid

    @property
    def number_in_node(self) -> int:
        """The number a message to this one node has to carry."""
        return self.groupId if self.foreign_group is None else self.foreign_group

    def group_confirmed(self) -> None:
        """The node has said that it is in ``groupId``."""
        self.group_pending = False
        self.foreign_group = None

    def colour_sent(self, flags: int, **look: Optional[int]) -> bool:
        """A colour went out (OPC_CONTROL), with those of LOOK it carries.

        Like this one, the methods below return whether the list of devices
        looks different now.
        """
        look = {name: int(value) & 0xFF for name, value in look.items() if value is not None}
        shown_flags = int(flags) & RL_FLAGS_STATE_MASK
        self.look_settles_ts = 0.0
        if flags & RL_FLAG_ARM_ON_SYNC:
            self.armed_look = {**look, "offset": bool(flags & RL_FLAG_OFFSET_MODE)}
            return self._look_sent(flags=shown_flags)
        self.armed_look = None
        return self._look_sent(flags=shown_flags, **look)

    def preset_sent(self, flags: int, preset_id: int, brightness: int) -> bool:
        """A preset stored in WLED was called. Only the node knows its effect.
        An armed colour stays armed."""
        self.presetId = int(preset_id) & 0xFF
        return self._look_sent(
            flags=int(flags) & RL_FLAGS_STATE_MASK, effectId=None, brightness=int(brightness) & 0xFF)

    def armed_colour_fired(self, offset_s: float = 0.0) -> bool:
        """The SYNC went out that an armed colour waits for. ``offset_s``: how
        much later the node applies a colour with an offset."""
        armed, self.armed_look = self.armed_look, None
        if armed is None:
            return False
        if armed.pop("offset") and offset_s > 0:
            self.look_settles_ts = time.time() + offset_s + LOOK_MARGIN_S
        return self._look_sent(**armed)

    def look_unknown(self) -> bool:
        """The node was restarted and shows its start colour."""
        self.armed_look, self.look_settles_ts = None, 0.0
        return self._look_sent(**dict.fromkeys(LOOK))

    def _look_sent(self, **look: Optional[int]) -> bool:
        """``None``: the value changes, the host cannot tell to what."""
        news = False
        for name, value in look.items():
            if value is not None:
                if value == getattr(self, name):
                    continue  # right whether the node has heard it or not
                setattr(self, name, value)
                news = True
            # After the value: a status that comes in between wins as a whole.
            if name not in self.unconfirmed:
                self.unconfirmed = [*self.unconfirmed, name]
                news = True
        return news

    def update_from_identify(self, version, dev_type, groupId, mac6_bytes, host_rssi=None, host_snr=None):
        self.version = int(version) if version is not None else self.version
        if dev_type is not None:
            self.caps = int(dev_type)
            self.dev_type = int(dev_type)

        # A node the host has no group for brings its own along. Not when the
        # host has just taken it out of its group: then the node only has not
        # heard of it, and the number may belong to another group by now.
        if self.groupId == 0 and groupId and not self.group_pending:
            self.groupId = int(groupId) & 0xFF

        if host_rssi is not None:
            self.host_rssi = int(host_rssi)
        if host_snr is not None:
            self.host_snr = int(host_snr)

        self.last_seen_ts = time.time()

        try:
            self.mark_online()
        except Exception:
            # swallow-ok: best-effort fallback; caller proceeds with safe default
            pass

    def update_from_status(self, flags, configByte, effectId, brightness, vbat_mV, node_rssi, node_snr, host_rssi=None, host_snr=None):
        # P_StatusReply byte 2 was renamed presetId -> effectId 2026-04-25
        # (semantics shift to active segment mode index). presetId is no
        # longer touched by status; it remains the host-tracked "what preset
        # have I told this device to load".
        if time.time() >= self.look_settles_ts:
            reported = {"flags": flags, "effectId": effectId, "brightness": brightness}
            self.unconfirmed = [name for name in self.unconfirmed if reported[name] is None]
        if flags is not None:
            self.flags = int(flags) & RL_FLAGS_STATE_MASK
            self.dimmed = bool(int(flags) & RL_FLAG_DIMMED)
            if not self.flags & RL_FLAG_ARM_ON_SYNC:
                self.armed_look = None  # the node has missed it
        self.configByte = int(configByte) & 0xFF if configByte is not None else self.configByte
        self.effectId = int(effectId) & 0xFF if effectId is not None else self.effectId
        self.brightness = int(brightness) & 0xFF if brightness is not None else self.brightness

        self.voltage_mV = int(vbat_mV) if vbat_mV is not None else self.voltage_mV
        self.node_rssi = int(node_rssi) if node_rssi is not None else self.node_rssi
        self.node_snr = int(node_snr) if node_snr is not None else self.node_snr
        if host_rssi is not None:
            self.host_rssi = int(host_rssi)
        if host_snr is not None:
            self.host_snr = int(host_snr)

        self.last_seen_ts = time.time()

        try:
            self.mark_online()
        except Exception:
            # swallow-ok: best-effort fallback; caller proceeds with safe default
            pass

    def mark_online(self) -> None:
        self.link_online = True
        self.link_ts = time.time()
        self.link_error = None

    def mark_offline(self, reason: str = "") -> None:
        self.link_online = False
        self.link_ts = time.time()
        self.link_error = reason or None

    def ack_clear(self) -> None:
        self.last_ack = {"ok": False, "opcode": None, "status": None, "seq": None, "ts": 0.0}

    def ack_update(self, opcode: int, status: int, seq=None, host_rssi=None, host_snr=None) -> None:
        self.last_ack = {
            "ok": int(status) == 0,
            "opcode": int(opcode),
            "status": int(status),
            "seq": int(seq) if seq is not None else None,
            "ts": time.time(),
        }
        if host_rssi is not None:
            self.host_rssi = int(host_rssi)
        if host_snr is not None:
            self.host_snr = int(host_snr)

        self.last_seen_ts = time.time()
        try:
            self.mark_online()
        except Exception:
            # swallow-ok: best-effort fallback; caller proceeds with safe default
            pass

    def ack_ok(self) -> bool:
        return bool(self.last_ack["ok"])


class RL_DeviceGroup:
    def __init__(
        self,
        name: str,
        static_group: int = 0,
        dev_type: int = 0,
        network_id: Optional[str] = None,
        lap_pct: Optional[float] = None,
        deleted: bool = False,
        uid: Optional[str] = None,
    ):
        # Stays with the group for good, also when it gets another name or
        # number and when a snapshot is loaded. The number is what goes out on
        # the radio; the uid never does.
        self.uid: str = str(uid) if uid else str(uuid.uuid4())
        self.name: str = name
        self.static_group: int = static_group
        self.dev_type: int = int(dev_type)
        # Multi-network: a group never spans networks (hard-enforced
        # in Stage 3's bulk_set_group validation). ``None`` means
        # "default network" pre-migration; v1->v2 persistence
        # migration backfills this from the singleton default
        # network so every persisted group carries a stable id.
        self.network_id: Optional[str] = str(network_id) if network_id else None
        # Where the group stands on the lap, in percent (0 = start/finish), or
        # ``None``. Kept on the group, not under its id, so it follows the
        # group when the operator reorders the list. See
        # :func:`racelink.domain.track.lap_positions`.
        self.lap_pct: Optional[float] = float(lap_pct) if lap_pct is not None else None
        # A gap: the group is gone, its number is kept free. See
        # :mod:`racelink.domain.group_numbers`.
        self.deleted: bool = bool(deleted)

    @classmethod
    def gap(cls) -> "RL_DeviceGroup":
        # The name is what a host that does not know gaps will show.
        return cls("(deleted)", deleted=True)


#: The network *kinds* RaceLink understands. ``"rf"`` is the historical
#: LoRa-gateway network; ``"ethernet"`` is the IP/LAN network kind. The
#: tuple is the validation allow-list — any unknown value normalises back
#: to ``"rf"`` so a corrupt/forward-incompatible payload degrades safely.
NETWORK_KIND_RF = "rf"
NETWORK_KIND_ETHERNET = "ethernet"
VALID_NETWORK_KINDS = (NETWORK_KIND_RF, NETWORK_KIND_ETHERNET)


class RL_Network:
    """A logical RaceLink network that devices and (for RF) a gateway share.

    ``kind`` discriminates the network *type*:

    * ``"rf"`` (default, backward-compatible) — one LoRa channel + sync-word
      band bound to a gateway. The hardware MAC of the bound gateway is
      stored so a hardware swap (same identity, different physical unit) is
      just a re-bind, not a re-create. ``rf_config`` mirrors the wire-format
      P_RfConfig dict (freq_hz / bw_khz_x10 / sf / cr_den / sync_word /
      tx_power_dbm / preamble) and ``channel_id`` is the region-table
      pointer; ``gateway_mac`` carries the binding.
    * ``"ethernet"`` — an IP/LAN network where the host NIC itself is the
      transport. ``gateway_mac`` / ``region`` / ``channel_id`` / ``rf_config``
      are irrelevant and stay ``None``; routing binds via the transport's
      stamped ``network_id`` instead of a gateway MAC.

    Stable across reboots; ``id`` is a UUID4 string.
    """

    def __init__(
        self,
        id: Optional[str] = None,
        name: str = "Default",
        gateway_mac: Optional[str] = None,
        region: str = "EU868",
        channel_id: Optional[int] = None,
        rf_config: Optional[dict] = None,
        created_ts: Optional[float] = None,
        kind: str = NETWORK_KIND_RF,
        eth_config: Optional[dict] = None,
    ):
        self.id: str = str(id) if id else str(uuid.uuid4())
        self.name: str = str(name)
        self.kind: str = self._normalize_kind(kind)
        self.gateway_mac: Optional[str] = str(gateway_mac).upper() if gateway_mac else None
        self.region: str = str(region)
        self.channel_id: Optional[int] = int(channel_id) if channel_id is not None else None
        self.rf_config: Optional[dict] = dict(rf_config) if isinstance(rf_config, dict) else None
        # Ethernet-kind networks carry IP transport settings here (node/host
        # UDP ports, bind/broadcast host, discovery mode) — the symmetric
        # counterpart to ``rf_config`` for RF networks. ``None`` for RF.
        self.eth_config: Optional[dict] = dict(eth_config) if isinstance(eth_config, dict) else None
        self.created_ts: float = float(created_ts) if created_ts is not None else time.time()

    @staticmethod
    def _normalize_kind(kind) -> str:
        """Coerce ``kind`` to a known value, defaulting to ``"rf"``.

        ``None`` / empty / unknown all fall back to ``"rf"`` so legacy
        payloads (pre-``kind``) and any forward-incompatible value load as
        the historical RF network rather than raising.
        """
        text = str(kind or NETWORK_KIND_RF).strip().lower()
        return text if text in VALID_NETWORK_KINDS else NETWORK_KIND_RF
