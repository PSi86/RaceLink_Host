"""Discovery service for device identification via the gateway.

Coordinates an OPC_DEVICES broadcast, collects ``IDENTIFY_REPLY``
events from any node that responds within the gateway's RX
window, and reconciles the replies into the device repository
(creating new ``RL_Device`` records, updating existing ones,
preserving operator-set name/groupId for already-known macs).

Public API:

* :meth:`DiscoveryService.discover_devices` — fire one OPC_DEVICES
  on a single ``group_filter`` value, drain the reply window,
  return ``{"found": N, ...}``. The default ``group_filter=255``
  is the historical wire fallback; the operator-facing default is
  ``group_filter=0`` (Unconfigured) and is set by the API caller —
  see ``docs/reference/broadcast-ruleset.md`` for the design rule.
  The search is always a broadcast; the group number in it decides who
  answers: 0 = devices without a group, 1..254 = that group, 255 = all.

Threading: typically driven by the task manager from a worker
thread (the operator clicks "Discover" → web route → task →
this service). The reply-collection path builds a wildcard
:class:`PendingMatcher` and waits via
:meth:`GatewayService.send_and_match`; the matcher exits on
idle-timeout after the last late-comer goes quiet.
"""

from __future__ import annotations

import logging

from ..transport import LP, mac_last3_from_hex
from ..transport.broadcast_fanout import broadcast_fanout, resolve_broadcast_transports
from . import rf_timing
from .pending_requests import PendingMatcher

logger = logging.getLogger(__name__)


class DiscoveryService:
    def __init__(self, controller, gateway_service):
        self.controller = controller
        self.gateway_service = gateway_service

    @property
    def transport(self):
        return getattr(self.controller, "transport", None)

    def discover_devices(self, *, group_filter=255, target_device=None,
                         add_to_group=-1, transport=None, rounds=1,
                         first_answer_wait=None, on_wait=None) -> dict:
        """Trigger an ``OPC_DEVICES`` broadcast and collect IDENTIFY_REPLYs.

        Transport selection:

        * ``transport`` set (Stage 3 Part F) — scan exactly that gateway
          instance. The channel-scan service uses this to walk a region's
          channels on one gateway while the others stay on their settings.
        * ``target_device`` set — unicast re-identify of one device; routed
          to the device's bound transport.
        * Neither set (the operator's "Discover Devices") — **fan out across
          every attached transport**. A broadcast discovery must reach every
          RF gateway *and* every Ethernet network; the "primary" transport
          slot must never gate which gateways are probed (otherwise the set
          that gets served depends on attach order). This mirrors the
          status-service broadcast fan-out (Bug 5). Replies route into
          per-``gateway_id`` registry buckets, so concurrent RX from
          multiple gateways cannot cross-talk.

        Known nodes that answer without a group are sent the group the host has
        stored for them, unless ``add_to_group`` gives them a new one. This
        happens after the last answer, so it does not disturb the search. With
        ``transport`` set the caller decides about that: the channel scan
        retunes the gateway right after this call.

        ``rounds``: how often to ask at most. A gateway is asked again as long
        as the round before has brought a further node, because an answer can
        be lost when all nodes answer at once.

        ``first_answer_wait``: ``transport -> seconds``, how long to wait for
        the first answer. Without it the whole window of 5 s, which also hears
        nodes that are just restarting and announce themselves.

        ``on_wait``: called as ``(transport, state)`` for every change of what
        the search is waiting for, from the thread of that transport.
        ``state`` has ``round`` and ``rounds``, ``answered`` (different nodes so
        far), ``done``, and ``window_s`` and ``deadline`` (monotonic time): the
        round ends then unless a further answer arrives. Both are ``None``
        while the question is being sent and when the search is done.
        """
        def on_transport(t):
            return self._discover_on_transport(
                t, group_filter, target_device, rounds, first_answer_wait, on_wait,
            )

        if transport is not None:
            return self._discover(on_transport, target_device, add_to_group, transport, rounds)
        with self.gateway_service.hold_group_restores():
            return self._discover(on_transport, target_device, add_to_group, None, rounds)

    def _discover(self, on_transport, target_device, add_to_group, transport, rounds) -> dict:
        # Resolve the transports to probe (see docstring).
        if transport is not None:
            transports = [transport]
        elif target_device is not None:
            routed = None
            try:
                routed = self.controller.transport_for_device(target_device.addr)
            except Exception:
                logger.debug(
                    "discover_devices: transport_for_device raised for %s",
                    getattr(target_device, "addr", "?"), exc_info=True,
                )
            transports = [t for t in (routed or self.transport,) if t is not None]
        else:
            # Operator broadcast: every attached transport, never just the
            # primary slot. ``resolve_broadcast_transports(target=None)``
            # returns all attached (with the singleton fallback for the
            # early-boot / reconnect window); a single-gateway deployment
            # collapses to a 1-element list and behaves like the legacy
            # single-send path.
            transports = resolve_broadcast_transports(
                self.controller, target=None,
                label="discover_devices",
                fallback_transport=self.transport,
            )

        if not transports:
            logger.warning("getDevices: communicator not ready")
            return {"found": 0, "responders": set(), "answers": {}, "assigned_group": None}

        # Probe each transport. A 1-element list runs inline (byte-identical
        # to the pre-fan-out path); 2+ transports fan out in parallel daemon
        # threads so wall-clock is ~1 × (airtime + reply window) instead of
        # N ×. The outer join budget sits just above the per-transport
        # matcher ceiling so the inner idle/max-timeout owns the wait.
        responders: set[str] = set()
        answers: dict[str, int] = {}
        found = 0
        if len(transports) == 1:
            sub = on_transport(transports[0])
            responders |= set(sub.get("responders") or ())
            answers.update(sub.get("answers") or {})
            found += int(sub.get("found") or 0)
        else:
            fanout_results = broadcast_fanout(
                transports,
                on_transport,
                timeout_s=rounds * rf_timing.COLLECT_MAX_CEILING_S + 1.0,
                label="discover_devices",
            )
            for r in fanout_results:
                sub = r.outcome if isinstance(r.outcome, dict) else None
                if sub is None:
                    # Worker raised / timed out — broadcast_fanout already
                    # logged the per-transport detail; skip its (absent)
                    # responders rather than poisoning the merged result.
                    continue
                responders |= set(sub.get("responders") or ())
                answers.update(sub.get("answers") or {})
                found += int(sub.get("found") or 0)

        assigned_group = None
        if add_to_group > 0 and add_to_group < 255:
            assigned_group = int(add_to_group)
            for addr in responders:
                dev = self.controller.getDeviceFromAddress(addr)
                if not dev:
                    continue
                dev.move_to_group(assigned_group)
                self.gateway_service.forget_group_restore(addr)
                self.controller.setNodeGroupId(dev)
            # First device(s) landing in a network-agnostic group stamp its
            # network (and thus RF/Ethernet kind); see
            # ``Controller.reconcile_group_network``.
            try:
                self.controller.reconcile_group_network(assigned_group)
            except Exception:
                logger.debug(
                    "discover_devices: reconcile_group_network raised for group %s",
                    assigned_group, exc_info=True,
                )

        return {
            "found": found, "responders": responders, "answers": answers,
            "assigned_group": assigned_group,
        }

    def _discover_on_transport(self, transport, group_filter, target_device, rounds,
                               first_answer_wait, on_wait) -> dict:
        """Ask on a single transport, up to ``rounds`` times, until no further
        node answers."""
        answers: dict[str, int] = {}
        number = 1

        def report(heard=(), window_s=None, deadline=None, done=False):
            if on_wait is None:
                return
            try:
                on_wait(transport, {
                    "round": number, "rounds": rounds, "answered": len(answers.keys() | set(heard)),
                    "window_s": window_s, "deadline": deadline, "done": done,
                })
            except Exception:
                # swallow-ok: only for display, it must not end the search
                logger.debug("discover_devices: on_wait raised", exc_info=True)

        first_s = first_answer_wait(transport) if first_answer_wait is not None else None
        for number in range(1, rounds + 1):
            report()
            heard = self._ask(
                transport, group_filter, target_device, first_s,
                lambda events, window_s, deadline: report(self._reported_groups(events), window_s, deadline),
            )
            further = heard.keys() - answers.keys()
            answers.update(heard)
            logger.debug(
                "search on %s, round %d: %d answered, %d of them for the first time",
                getattr(transport, "ident_mac", "?"), number, len(heard), len(further),
            )
            if not further:
                break
        report(done=True)
        return {"found": len(answers), "responders": set(answers), "answers": answers}

    def _reported_groups(self, events) -> dict[str, int]:
        """``{mac: reported group}`` of the ``IDENTIFY_REPLY`` events."""
        answers: dict[str, int] = {}
        for ev in events:
            mac6 = ev.get("mac6")
            if isinstance(mac6, (bytes, bytearray)) and len(mac6) == 6:
                mac = bytes(mac6).hex()
            else:
                mac = self.controller._to_hex_str(ev.get("sender3"))
            if mac:
                answers[mac.upper()] = int(ev.get("groupId") or 0) & 0xFF
        return answers

    def _ask(self, transport, group_filter, target_device, first_s, on_window) -> dict[str, int]:
        """Send one ``OPC_DEVICES`` on a single transport and collect the
        IDENTIFY_REPLYs that arrive through it.

        Returns ``{mac: reported group}``. The matcher is scoped to the
        transport's ``ident_mac`` so, under the multi-transport fan-out, each
        transport only counts the replies that came back on its own radio (the
        per-``gateway_id`` registry bucket).
        """
        self.gateway_service.install_transport_hooks(transport=transport)

        if target_device is None:
            recv3 = b"\xFF\xFF\xFF"
            group_id = int(group_filter) & 0xFF
        else:
            recv3 = mac_last3_from_hex(target_device.addr)
            group_id = int(target_device.number_in_node) & 0xFF

        logger.debug(
            "GET_DEVICES -> recv3=%s group=%d flags=%d gw=%s",
            recv3.hex().upper(), group_id, 0, getattr(transport, "ident_mac", "?"),
        )

        try:
            transport.drain_events(0.0)
        except Exception:
            logger.debug("RaceLink: drain_events before discover raised", exc_info=True)

        # Plan Phase C (revised): GET_DEVICES is the one call where the
        # responder count is genuinely unknown (a fresh device could answer),
        # so we keep the hard ceiling at 5 s. Idle-based termination still
        # lets us return early once the last late-comer has gone quiet for
        # 600 ms. ``expected_count`` is a large sentinel so the matcher
        # never exits on count — only idle or max-timeout terminate it.
        matcher = PendingMatcher(
            sender_filter=None,  # wildcard — any device may answer
            expected_opcode=int(LP.OPC_DEVICES) & 0x7F,
            gateway_id=getattr(transport, "ident_mac", None),
            discriminator_field="reply",
            discriminator_value="IDENTIFY_REPLY",
            expected_count=2**31,
            idle_timeout_s=rf_timing.COLLECT_IDLE_TIMEOUT_S,
            first_timeout_s=first_s,
            max_timeout_s=max(rf_timing.COLLECT_MAX_CEILING_S, first_s or 0.0),
            on_window=on_window,
        )
        replies, _reason = self.gateway_service.send_and_match(
            lambda: transport.send_get_devices(recv3=recv3, group_id=group_id, flags=0),
            matcher,
            transport=transport,
        )
        return self._reported_groups(replies)
