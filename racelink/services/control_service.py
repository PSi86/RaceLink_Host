"""Control message service for active device/group operations.

Method naming mirrors the protocol opcodes:

- ``send_wled_preset`` sends a WLED preset id (``OPC_PRESET``, 4 B fixed
  body). The preset must already exist in the device's active
  ``presets.json``.
- ``send_control`` sends a direct effect-parameter packet (``OPC_CONTROL``,
  variable-length body). The opcode and this method are protocol-level —
  not WLED-specific — so future lighting backends can re-use the same
  packet shape.
- ``send_rl_preset_by_id`` resolves a stable RL-preset id to its
  persisted 14-field parameter snapshot, then dispatches through
  ``send_control``.
"""

from __future__ import annotations

import logging
from typing import Optional

from ..domain import USER_FLAG_KEYS, build_flags_byte
from ..domain.flags import RL_FLAG_ARM_ON_SYNC, RL_FLAGS_STATE_MASK
from ..transport import mac_last3_from_hex
from ..transport.broadcast_fanout import (
    broadcast_fanout,
    resolve_broadcast_transports,
)
from ..transport.broadcast_target import BroadcastTarget

logger = logging.getLogger(__name__)


class ControlService:
    def __init__(self, controller, gateway_service):
        self.controller = controller
        self.gateway_service = gateway_service

    @property
    def transport(self):
        return getattr(self.controller, "transport", None)

    def _require_transport(self, context: str):
        """Return the active transport or ``None`` after logging a warning.

        Callers should bind the return value to a local variable and guard on
        it so both the runtime check and the static type-narrowing apply at
        the same site.
        """
        transport = self.transport
        if transport is None:
            logger.warning("%s: communicator not ready", context)
            return None
        return transport

    def _transport_for_group_send(self, group_id, context: str):
        """Stage 3 Part G: resolve the transport that owns the network
        this group's broadcast should ride. Falls back to the
        singleton at N=1 / for legacy unmigrated groups.

        Returns ``None`` after logging when no transport is attached
        — the call site bails the same way :meth:`_require_transport`
        bails.
        """
        controller = getattr(self, "controller", None)
        routed = None
        if controller is not None:
            try:
                routed = controller.transport_for_group(group_id)
            except Exception:
                # swallow-ok: routing helper is best-effort; fall back
                # to the singleton so single-gateway deployments
                # always work even if the group repo is malformed.
                routed = None
        if routed is None:
            routed = self.transport
        if routed is None:
            logger.warning("%s: communicator not ready", context)
            return None
        return routed

    def _transport_for_device_send(self, target_device, context: str):
        """Stage 3 Part G: resolve the transport bound to the
        target_device's network. Same fallback pattern as
        :meth:`_transport_for_group_send`.
        """
        controller = getattr(self, "controller", None)
        routed = None
        if controller is not None:
            try:
                addr = str(getattr(target_device, "addr", "") or "")
                if addr:
                    routed = controller.transport_for_device(addr)
            except Exception:
                # swallow-ok: routing helper is best-effort. A missing
                # ``transport_for_device`` (older controller / test
                # fake) falls through to the singleton below; the
                # gateway_id contract from Part C still gates the
                # actual send so a misroute can't silently succeed.
                routed = None
        if routed is None:
            # Same rule as ``setNodeGroupId``: only fall back to the single
            # slot when there is genuinely nothing to route by. With several
            # transports attached, "unresolved" means the device's network
            # has no gateway right now, and guessing a transport turns a
            # clear configuration problem into a mystery timeout.
            transports = list(getattr(controller, "transports", None) or []) \
                if controller is not None else []
            if len(transports) > 1:
                hint = ""
                try:
                    hint = controller._no_route_hint(
                        getattr(target_device, "network_id", None)
                    )
                except Exception:
                    # swallow-ok: the hint is cosmetic detail on a message
                    # we are already emitting; an older controller / test
                    # fake without the helper still gets the warning.
                    hint = "its network has no attached gateway"
                logger.warning(
                    "%s: no transport for %s — %s", context,
                    getattr(target_device, "addr", "?"), hint,
                )
                return None
            routed = self.transport
        if routed is None:
            logger.warning("%s: communicator not ready", context)
            return None
        return routed

    @staticmethod
    def _was_sent(outcome, context: str) -> bool:
        """True if the gateway has sent the message; otherwise log the reason.

        The messages of this service have no ACK, so the outcome of the send
        (:class:`SendOutcome`) is all the Host learns about them. ``None``
        means "no opinion", as in :func:`broadcast_fanout`.
        """
        if outcome is None or outcome:
            return True
        logger.warning(
            "%s: message not sent (%s)", context,
            getattr(outcome, "reason_name", "") or getattr(outcome, "code", "unknown"),
        )
        return False

    def _send_to_group(self, group_id: int, send, *, target: Optional[BroadcastTarget],
                       context: str):
        """Run ``send(transport)`` on every gateway a group message goes to.

        Without ``target`` that is the gateway of the group's network, with
        ``target`` those of all listed networks, in parallel.

        Returns ``(ok, reached)``. ``ok`` is True only if every one of them
        has sent the message. ``reached(device)`` tells whether the gateway of
        a device's network has, so that only those devices are shown with the
        new state.
        """
        if target is None:
            transport = self._transport_for_group_send(group_id, context)
            ok = transport is not None and self._was_sent(send(transport), context)
            return ok, lambda _device: ok

        transports = resolve_broadcast_transports(
            self.controller, target, label=context, fallback_transport=self.transport,
        )
        results = broadcast_fanout(transports, send, label=context)
        for result in results:
            self._was_sent(result.outcome, context)
        missed = [result.transport for result in results if not result.ok]
        if not missed or len(missed) == len(results):
            ok = bool(results) and not missed
            return ok, lambda _device: ok

        def reached(device) -> bool:
            routed = self.controller.transport_for_network(getattr(device, "network_id", None))
            return not any(routed is transport for transport in missed)

        return False, reached

    def _note_flags_sent(self, device, flags: int, *, can_wait: bool = True) -> None:
        """Mirror the flags of a colour message onto the device it went to.

        ``can_wait``: whether the node arms the message if it says so. It does
        not with a WLED preset, that is applied at once.
        """
        device.flags = int(flags) & RL_FLAGS_STATE_MASK
        watch = getattr(self.controller, "dimming_watch", None)
        if watch is not None:
            watch.colour_sent(device, int(flags) if can_wait else int(flags) & ~RL_FLAG_ARM_ON_SYNC)

    @staticmethod
    def _coerce_preset_values(flags, preset_id, brightness, *, fallback=None):
        if fallback is not None:
            flags = fallback.flags if flags is None else flags
            preset_id = fallback.presetId if preset_id is None else preset_id
            brightness = fallback.brightness if brightness is None else brightness
        return int(flags) & 0xFF, int(preset_id) & 0xFF, int(brightness) & 0xFF

    def _update_group_preset_cache(self, group_id: int, flags: int, preset_id: int, brightness: int, *, reached) -> None:
        for device in self.controller.device_repository.list():
            try:
                if (int(getattr(device, "groupId", 0)) & 0xFF) != group_id or not reached(device):
                    continue
                self._note_flags_sent(device, flags, can_wait=False)
                device.presetId = preset_id
                device.brightness = brightness
            except Exception:
                # swallow-ok: bulk cache update keeps going on the
                # remaining devices. Per-device failure here means
                # malformed groupId / non-int field — a data quality
                # issue worth diagnosing, so debug-log with traceback
                # rather than silently dropping (B5).
                logger.debug(
                    "group-preset cache update skipped device %r",
                    getattr(device, "addr", "?"),
                    exc_info=True,
                )
                continue

    def _apply_control_locally(self, dev, *, flags: int, params: dict, brightness_val: int, brightness_present: bool) -> None:
        """Mirror what we just told the device onto the local DTO so the
        device-table renders the new state immediately.

        Iteration 9: ``OPC_CONTROL`` is RESP_NONE on the wire (per
        ``racelink_proto_auto.py::RULES``), so nothing confirms it. The
        just-sent fields are mirrored here as soon as the gateway has
        sent the message, and only then. The
        symmetric eager-update for ``OPC_PRESET`` lives in
        ``send_device_preset`` / ``_update_group_preset_cache``.

        ``presetId`` is intentionally NOT touched — it's the host's
        "last preset id I asked the device to apply" tracker. The
        ``send_rl_preset_by_id`` path stamps it separately with the
        applied RL-preset id; raw ``send_control`` callers (e.g. scene
        ``rl_effect`` actions) shouldn't overwrite that.
        """
        try:
            self._note_flags_sent(dev, flags)
            mode = params.get("mode")
            if mode is not None:
                dev.effectId = int(mode) & 0xFF
            # Brightness only mirrors when the wire frame actually
            # carried a brightness byte (HAS_BRI). Otherwise the prior
            # device brightness stays — matches the "absent fields keep
            # their previous value" semantic of OPC_CONTROL's fieldMask.
            if brightness_present:
                dev.brightness = int(brightness_val) & 0xFF
        except Exception:
            # swallow-ok: best-effort cache mirror — wire send already
            # succeeded, this just keeps the UI in sync. A failure here
            # (malformed dev field) is worth a debug log so a recurring
            # data-quality issue surfaces.
            logger.debug(
                "_apply_control_locally skipped on dev %r",
                getattr(dev, "addr", "?"),
                exc_info=True,
            )

    def _update_group_control_cache(self, group_id: int, *, flags: int, params: dict, brightness_val: int, brightness_present: bool, reached) -> None:
        for device in self.controller.device_repository.list():
            try:
                if (int(getattr(device, "groupId", 0)) & 0xFF) != group_id or not reached(device):
                    continue
            except Exception:
                logger.debug(
                    "group-control cache filter skipped device %r",
                    getattr(device, "addr", "?"),
                    exc_info=True,
                )
                continue
            self._apply_control_locally(
                device,
                flags=flags,
                params=params,
                brightness_val=brightness_val,
                brightness_present=brightness_present,
            )

    def send_device_indicate(self, target_device, indicator_type: int, duration_sec: int) -> bool:
        """Send OPC_INDICATE to a single node (receiver = last3 of target_device.addr).

        Returns ``True`` if the gateway has sent the message, ``False`` if it
        has not or the transport is not ready. No local state is updated: the indicator
        is a transient visual overlay on the device, and the device restores
        its pre-indicator state when ``duration_sec`` expires via the
        snapshot logic in ``racelink_wled.cpp``.
        """
        transport = self._transport_for_device_send(target_device, "sendDeviceIndicate")
        if transport is None:
            return False

        recv3 = mac_last3_from_hex(target_device.addr)
        type_b = int(indicator_type) & 0xFF
        dur_b = int(duration_sec) & 0xFF
        if not self._was_sent(transport.send_indicate(
            recv3=recv3,
            indicator_type=type_b,
            duration_sec=dur_b,
        ), "sendDeviceIndicate"):
            return False
        logger.debug(
            "RL: Indicate device %s: type=%d duration=%ds",
            target_device.addr,
            type_b,
            dur_b,
        )
        return True

    def send_device_preset(self, target_device, flags=None, preset_id=None, brightness=None) -> bool:
        """Send OPC_PRESET to a single node (receiver = last3 of targetDevice.addr).

        Returns ``True`` if the gateway has sent the message, ``False``
        if it has not or the transport is not ready. Pre-B2 fix this fell off the end
        as ``None``, which the wrapper :meth:`send_wled_preset`
        misinterpreted as success — operators saw 200 OK with no packet
        on the wire.
        """
        transport = self._transport_for_device_send(target_device, "sendDevicePreset")
        if transport is None:
            return False

        recv3 = mac_last3_from_hex(target_device.addr)
        group_id = int(target_device.number_in_node) & 0xFF
        flags_b, preset_b, brightness_b = self._coerce_preset_values(
            flags,
            preset_id,
            brightness,
            fallback=target_device,
        )

        if not self._was_sent(transport.send_preset(
            recv3=recv3,
            group_id=group_id,
            flags=flags_b,
            preset_id=preset_b,
            brightness=brightness_b,
        ), "sendDevicePreset"):
            return False

        self._note_flags_sent(target_device, flags_b, can_wait=False)
        target_device.presetId = preset_b
        target_device.brightness = brightness_b
        logger.debug(
            "RL: Updated Device %s: flags=0x%02X presetId=%d brightness=%d",
            target_device.addr,
            target_device.flags,
            target_device.presetId,
            target_device.brightness,
        )
        return True

    def send_group_preset(self, group_id, flags, preset_id, brightness,
                          *, target: Optional[BroadcastTarget] = None) -> bool:
        """Broadcast OPC_PRESET to a group; update local cache for matching devices.

        Routing model:

        * ``target=None`` (default, scene-runner case): route via
          ``transport_for_group(group_id)``. A group exists on exactly
          one network in the schema, so this lands the broadcast on
          that network's gateway and nowhere else — byte-identical to
          the pre-target-kwarg behaviour.
        * ``target=BroadcastTarget(...)``: cross-network broadcast.
          Each listed network receives ``recv3=FFFFFF + group_id``
          frames in parallel via :func:`broadcast_fanout`. Used for
          operational fleet-wide commands (e.g. broadcast group=255
          power-off) where the same group_id meaning is replicated
          across networks.

        Returns ``True`` if every addressed gateway has sent the message,
        ``False`` if one has not or no transport could be addressed. The
        local cache changes only for devices whose gateway has sent it.
        """
        group_b = int(group_id) & 0xFF
        flags_b, preset_b, brightness_b = self._coerce_preset_values(flags, preset_id, brightness)
        ok, reached = self._send_to_group(
            group_b,
            lambda t: t.send_preset(
                recv3=b"\xFF\xFF\xFF",
                group_id=group_b,
                flags=flags_b,
                preset_id=preset_b,
                brightness=brightness_b,
            ),
            target=target,
            context="sendGroupPreset",
        )
        self._update_group_preset_cache(
            group_b, flags_b, preset_b, brightness_b, reached=reached,
        )
        return ok

    def send_wled_preset(self, *, targetDevice=None, targetGroup=None, params=None,
                         target: Optional[BroadcastTarget] = None):
        """Apply a classical WLED preset (OPC_PRESET) to a device or group.

        Accepts numeric ``presetId`` only. RaceLink-native RL-presets follow a
        separate path via :meth:`send_rl_preset_by_id`.

        Flag handling is identical to :meth:`send_control` (protocol
        contract, ``racelink_proto.h`` byte 1 on both opcodes). Honours the
        five user-intent flags from ``params``: ``arm_on_sync``, ``force_tt0``,
        ``force_reapply``, ``offset_mode``, ``keep_dimming``. ``POWER_ON``/``HAS_BRI`` are
        derived from brightness and never passed through from the caller.

        ``target``: forwarded to :meth:`send_group_preset` for cross-network
        broadcast fan-out (only meaningful with ``targetGroup``). Device-
        targeted preset routes via the device's bound transport and ignores
        ``target``.
        """
        if params is None:
            params = {}
        preset_id = int(params.get("presetId", 1))
        brightness = int(params.get("brightness", 0))
        flags = build_flags_byte(
            power_on=brightness > 0,
            has_bri=True,
            arm_on_sync=bool(params.get("arm_on_sync")),
            force_tt0=bool(params.get("force_tt0")),
            force_reapply=bool(params.get("force_reapply")),
            offset_mode=bool(params.get("offset_mode")),
            keep_dimming=bool(params.get("keep_dimming")),
        )

        # B2: propagate the underlying boolean — ``send_group_preset`` /
        # ``send_device_preset`` return False when the transport is
        # missing. Pre-fix this wrapper unconditionally returned True,
        # so a route or scene-runner caller saw success even though no
        # frame went out.
        if targetGroup is not None:
            return self.send_group_preset(
                int(targetGroup), flags, preset_id, brightness, target=target,
            )
        if targetDevice is not None:
            return self.send_device_preset(targetDevice, flags, preset_id, brightness)
        return False

    def send_offset(self, *, targetDevice=None, targetGroup=None,
                    mode="none",
                    target: Optional[BroadcastTarget] = None,
                    **mode_params) -> bool:
        """Send OPC_OFFSET (variable-length, 2..7 B body).

        ``mode`` selects the formula stored on the receiver and accepts
        either the int enum value (``OFFSET_MODE_LINEAR``) or its lowercase
        name (``"linear"``). Per-mode kwargs:

            "none":     (no extra args; clears stored config)
            "explicit": offset_ms
            "linear":   base_ms, step_ms
            "vshape":   base_ms, step_ms, center
            "modulo":   base_ms, step_ms, cycle

        With ``targetGroup=255`` the body's groupId is the broadcast sentinel
        — every device picks it up. The acceptance gate on subsequent
        OPC_CONTROL packets selects the participating subset.

        ``target`` (only meaningful with ``targetGroup``): when set,
        the broadcast fans out across the listed networks in parallel
        via :func:`broadcast_fanout`. When omitted, routing uses
        ``transport_for_group(targetGroup)`` — single-network send,
        matching the pre-target-kwarg behaviour. ``targetDevice``
        sends are always unicast-routed and ignore ``target``.

        Returns ``True`` if every addressed gateway has sent the message,
        ``False`` if one has not, no transport could be addressed or no
        target was provided.
        """
        if targetGroup is not None:
            group_b = int(targetGroup) & 0xFF
            ok, reached = self._send_to_group(
                group_b,
                lambda t: t.send_offset(
                    recv3=b"\xFF\xFF\xFF", group_id=group_b,
                    mode=mode, **mode_params,
                ),
                target=target,
                context="sendOffset",
            )
            watch = getattr(self.controller, "dimming_watch", None)
            if watch is not None:
                for device in self.controller.device_repository.list():
                    if group_b in (255, device.groupId) and reached(device):
                        watch.offset_sent(device, mode, mode_params)
            return ok
        if targetDevice is not None:
            transport = self._transport_for_device_send(targetDevice, "sendOffset")
            if transport is None:
                return False
            recv3 = mac_last3_from_hex(targetDevice.addr)
            group_b = int(targetDevice.number_in_node) & 0xFF
            return self._was_sent(transport.send_offset(
                recv3=recv3, group_id=group_b,
                mode=mode, **mode_params,
            ), "sendOffset")
        return False

    def send_rl_preset_by_id(
        self,
        preset_id,
        *,
        targetDevice=None,
        targetGroup=None,
        brightness_override=None,
    ):
        """Apply a RaceLink-native preset (OPC_CONTROL) by its stable int id.

        Loads the persisted parameter snapshot via ``rl_presets_service`` and
        delegates to :meth:`send_control` with the merged params.
        ``brightness_override`` (e.g. from a RotorHazard Quickset slider) takes
        precedence over the value saved in the preset. Flags stored with the
        preset (``arm_on_sync`` / ``force_tt0`` / ``force_reapply``) are
        forwarded as ``params[...]`` toggles so the direct sender picks them
        up via its existing flag-derivation logic.

        Returns ``True`` on success, ``False`` on unknown id / missing service.
        """
        rl_service = getattr(self.controller, "rl_presets_service", None)
        if rl_service is None:
            logger.warning("sendRlPresetById: rl_presets_service not wired")
            return False
        try:
            pid = int(preset_id)
        except (TypeError, ValueError):
            logger.warning("sendRlPresetById: invalid preset id %r", preset_id)
            return False

        preset = rl_service.get_by_id(pid)
        if preset is None:
            logger.warning("sendRlPresetById: preset id=%d not found", pid)
            return False

        merged = dict(preset.get("params") or {})
        if brightness_override is not None:
            merged["brightness"] = int(brightness_override)

        flags_meta = preset.get("flags") or {}
        for key in USER_FLAG_KEYS:
            if flags_meta.get(key):
                merged[key] = True

        ok = self.send_control(
            targetDevice=targetDevice,
            targetGroup=targetGroup,
            params=merged,
        )

        # Iteration 8: track the just-applied RL-preset id on the
        # targeted device so the Device Options dialog's "RaceLink
        # Preset" dropdown can pre-select it on next open. Without
        # this, ``dev.presetId`` stayed at whatever ``send_device_preset``
        # last wrote (a WLED preset id, possibly 0) and the dropdown
        # rendered with no selection. Mirror the same write to every
        # device in a target group so a fleet-apply also sticks.
        if ok:
            if targetDevice is not None:
                try:
                    targetDevice.presetId = pid & 0xFF
                except Exception:
                    # swallow-ok: best-effort cache update; the wire send
                    # already succeeded, the dropdown just won't pre-fill.
                    logger.debug(
                        "send_rl_preset_by_id: could not stamp presetId on %r",
                        getattr(targetDevice, "addr", "?"),
                        exc_info=True,
                    )
            elif targetGroup is not None:
                gid = int(targetGroup) & 0xFF
                for dev in self.controller.device_repository.list():
                    try:
                        if (int(getattr(dev, "groupId", 0)) & 0xFF) == gid:
                            dev.presetId = pid & 0xFF
                    except Exception:
                        logger.debug(
                            "send_rl_preset_by_id: group cache update skipped %r",
                            getattr(dev, "addr", "?"),
                            exc_info=True,
                        )
        return ok

    def send_control(self, *, targetDevice=None, targetGroup=None, params=None,
                     target: Optional[BroadcastTarget] = None):
        """Send OPC_CONTROL with the effect parameters from ``params``.

        Full-state semantics: every field present in ``params`` is included in
        the serialized body. Fields set to ``None`` (or missing entirely) are
        omitted via the ``fieldMask``/``extMask`` presence bits, so the
        receiver leaves them untouched.

        Flag handling matches :meth:`send_wled_preset`: ``POWER_ON`` derived
        from brightness, ``HAS_BRI`` always set when brightness is provided.

        ``target`` (only meaningful with ``targetGroup``): when set, the
        broadcast fans out across the listed networks in parallel via
        :func:`broadcast_fanout`. When omitted, routing uses
        ``transport_for_group(targetGroup)`` — single-network send,
        matching the pre-target-kwarg behaviour. ``targetDevice``
        sends are always unicast-routed and ignore ``target``.

        Return value and local cache follow :meth:`send_group_preset`.
        """
        # Stage 3 Part G: transport selection moves *after* the
        # target check below so the group-vs-device path can pick the
        # right per-network transport. We still need a quick "any
        # transport at all" probe so the body-build work doesn't run
        # when the host has no gateway attached.
        if self.transport is None and not list(
            getattr(self.controller, "transports", None) or []
        ):
            logger.warning("sendControl: communicator not ready")
            return False

        params = params or {}
        brightness = params.get("brightness")
        brightness_val = int(brightness) & 0xFF if brightness is not None else 0
        # Flag byte is identical for OPC_PRESET and OPC_CONTROL by protocol
        # contract (see comment in ``racelink_proto.h``). Composed via the
        # shared ``build_flags_byte`` helper.
        flags = build_flags_byte(
            power_on=brightness_val > 0,
            has_bri=True,
            arm_on_sync=bool(params.get("arm_on_sync")),
            force_tt0=bool(params.get("force_tt0")),
            force_reapply=bool(params.get("force_reapply")),
            offset_mode=bool(params.get("offset_mode")),
            keep_dimming=bool(params.get("keep_dimming")),
        )

        # Collect the kwargs for build_control_body(). Only pass fields
        # actually present in params so the builder emits a minimal body (any
        # unsupplied field stays out of fieldMask/extMask).
        ctrl_kwargs: dict = {}
        if brightness is not None:
            ctrl_kwargs["brightness"] = brightness_val
        for key in ("mode", "speed", "intensity", "custom1", "custom2", "custom3", "palette"):
            if key in params and params[key] is not None:
                ctrl_kwargs[key] = int(params[key]) & 0xFF
        for key in ("check1", "check2", "check3"):
            if key in params and params[key] is not None:
                ctrl_kwargs[key] = bool(params[key])
        for key in ("color1", "color2", "color3"):
            if key in params and params[key] is not None:
                ctrl_kwargs[key] = tuple(int(c) & 0xFF for c in params[key])

        brightness_present = brightness is not None

        if targetGroup is not None:
            group_b = int(targetGroup) & 0xFF
            ok, reached = self._send_to_group(
                group_b,
                lambda t: t.send_control(
                    recv3=b"\xFF\xFF\xFF",
                    group_id=group_b,
                    flags=flags,
                    **ctrl_kwargs,
                ),
                target=target,
                context="sendControl",
            )
            self._update_group_control_cache(
                group_b,
                flags=flags,
                params=params,
                brightness_val=brightness_val,
                brightness_present=brightness_present,
                reached=reached,
            )
            return ok
        if targetDevice is not None:
            transport = self._transport_for_device_send(targetDevice, "sendControl")
            if transport is None:
                return False
            recv3 = mac_last3_from_hex(targetDevice.addr)
            group_b = int(targetDevice.number_in_node) & 0xFF
            if not self._was_sent(transport.send_control(
                recv3=recv3,
                group_id=group_b,
                flags=flags,
                **ctrl_kwargs,
            ), "sendControl"):
                return False
            self._apply_control_locally(
                targetDevice,
                flags=flags,
                params=params,
                brightness_val=brightness_val,
                brightness_present=brightness_present,
            )
            logger.debug(
                "RL: Sent CONTROL to %s: flags=0x%02X fields=%s",
                targetDevice.addr,
                flags,
                sorted(ctrl_kwargs.keys()),
            )
            return True
        return False
