import unittest

from racelink.domain import RL_Device
from racelink.services.gateway_service import GatewayService
from racelink.services.pending_requests import PendingMatcher
from racelink.state.repository import DeviceRepository, GroupRepository
from racelink.transport import EV_STATE_CHANGED, GATEWAY_STATE_IDLE, LP
from racelink.transport.gateway_events import TX_REJECT_TXPENDING
from racelink.transport.gateway_serial import SendOutcome


# Helper: emulate the gateway closing a Timed RX window. Pre-Batch-B this
# was an EV_RX_WINDOW_CLOSED event; v4 expresses the same transition as
# an EV_STATE_CHANGED carrying a state byte that isn't RX_WINDOW (typically
# IDLE under setDefaultRxContinuous).
_RX_WINDOW_CLOSED_TRANSITION = {
    "type": EV_STATE_CHANGED,
    "state_byte": GATEWAY_STATE_IDLE,
    "state": "IDLE",
    "state_metadata_ms": 0,
}


class FakeTransport:
    def __init__(self):
        # Stage 3 Part C: every transport carries an ident_mac (set by
        # ``discover_and_open`` / ``enumerate_all``) so the matcher's
        # ``gateway_id`` filter has a stable anchor. Pin a synthetic
        # value here so this fake satisfies the Stage-3 contract
        # without any test having to remember the field exists.
        self.ident_mac = "TEST-GW"
        self.listeners = []
        self.tx_listeners = []
        self.sent_config = []
        self.sent_stream = []
        self.sent_set_group = []

    def add_listener(self, cb):
        self.listeners.append(cb)

    def remove_listener(self, cb):
        if cb in self.listeners:
            self.listeners.remove(cb)

    def add_tx_listener(self, cb):
        self.tx_listeners.append(cb)

    def send_config(self, **kwargs):
        self.sent_config.append(kwargs)

    def send_stream(self, **kwargs):
        self.sent_stream.append(kwargs)

    def send_set_group(self, recv3, group_id):
        self.sent_set_group.append({"recv3": recv3, "group_id": group_id})

    def emit(self, ev):
        # Stage 3 Part C: mirror the real transport's ``_emit`` tag —
        # every event leaving a transport carries its ident_mac so
        # downstream matcher / pending_expect lookups route correctly.
        if isinstance(ev, dict) and self.ident_mac:
            ev.setdefault("gateway_id", self.ident_mac)
        for cb in list(self.listeners):
            cb(ev)

    def drain_events(self, timeout_s=0.0):
        return []


class _FakeGroup:
    """Minimal group record — only the fields the network-relocation path
    reads (``name`` for the operator-facing note, ``network_id`` to decide
    whether the group belongs to the network being left)."""

    def __init__(self, group_id: int, name: str, network_id=None):
        self.groupId = group_id
        self.name = name
        self.network_id = network_id


class FakeController:
    def __init__(self):
        self.dev = RL_Device("AABBCCDDEEFF", 1, "Node")
        self.transport = FakeTransport()
        # Stage 2 Part 3: pending-expect dict is keyed by gateway_id.
        # Tests stamp under the legacy ``None`` slot for backwards-
        # compat with the existing single-gateway assertions.
        self._pending_expect = {}
        self._pending_config = {}
        self._transport_hooks_installed_for: set[int] = set()
        self.applied = []
        self.group_assignments = []
        self.reconciled_groups = []
        self._device_repository = DeviceRepository([self.dev])
        self._group_repository = GroupRepository([object(), object(), object(), object()])
        self._transports = [self.transport]

    # Mirror the real controller's pending-config helpers (A3). Tests
    # remain single-threaded so a real lock is not required, but the
    # method signatures must match so production code under test can
    # call them without monkey-patching.
    def stash_pending_config(self, recv3_hex: str, option: int, data0: int) -> None:
        self._pending_config[recv3_hex] = {
            "option": int(option) & 0xFF,
            "data0": int(data0) & 0xFF,
        }

    def take_pending_config(self, recv3_hex: str):
        return self._pending_config.pop(recv3_hex, None)

    # A5 + Stage 2 Part 3: same pattern for the unicast pending-expect
    # slot, now keyed by gateway_id so tests cover the multi-transport
    # behaviour. ``None`` keeps the legacy single-gateway code path.
    def set_pending_expect(self, dev, rule, opcode7, sender_last3, ts, *, gateway_id=None):
        self._pending_expect[gateway_id] = {
            "dev": dev,
            "rule": rule,
            "opcode7": int(opcode7),
            "sender_last3": str(sender_last3 or "").upper(),
            "ts": float(ts),
            "gateway_id": gateway_id,
        }

    def read_pending_expect(self, gateway_id=None):
        entry = self._pending_expect.get(gateway_id)
        if entry is not None:
            return entry
        if gateway_id is None and len(self._pending_expect) == 1:
            return next(iter(self._pending_expect.values()))
        return None

    def clear_pending_expect_if(self, expected) -> bool:
        if expected is None:
            return False
        gw_id = expected.get("gateway_id") if isinstance(expected, dict) else None
        if self._pending_expect.get(gw_id) is expected:
            self._pending_expect.pop(gw_id, None)
            return True
        return False

    def clear_pending_expect(self, gateway_id=None) -> None:
        if gateway_id is None:
            self._pending_expect.clear()
        else:
            self._pending_expect.pop(gateway_id, None)

    def _to_hex_str(self, value):
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).hex().upper()
        return str(value or "").upper()

    def getDeviceFromAddress(self, addr):
        addr = str(addr or "").upper()
        if addr in {self.dev.addr, self.dev.addr[-6:]}:
            return self.dev
        return None

    def _apply_config_update(self, dev, option, data0):
        self.applied.append((dev, option, data0))

    @property
    def transports(self):
        # Mirror the real controller's public accessor (used by the
        # gateway service's network-id resolution helper).
        return list(self._transports)

    @property
    def device_repository(self):
        return self._device_repository

    @property
    def group_repository(self):
        return self._group_repository

    def setNodeGroupId(self, dev, forceSet: bool = False, wait_for_ack: bool = True) -> bool:
        self.group_assignments.append((dev.addr, dev.groupId, forceSet, wait_for_ack))
        return True  # simulate ACK ok so the async worker exits cleanly

    def reconcile_group_network(self, group_id):
        # Record the call; the real reconcile's behaviour is covered by
        # test_network_boundary_enforcement.ReconcileGroupNetworkTests.
        self.reconciled_groups.append(int(group_id))
        return False

    def transport_for_device(self, addr):
        # Default: route via the single test transport so the Stage-3
        # cross-net guard in on_transport_event always validates ev_gw
        # against this transport's ident_mac. Tests that need a different
        # answer can monkey-patch this method on the instance.
        return self.transport


class GatewayServiceTests(unittest.TestCase):
    def test_send_and_wait_for_ack_marks_device_online(self):
        controller = FakeController()
        service = GatewayService(controller)

        def send_fn():
            controller.transport.emit(
                {
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_CONFIG,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                }
            )
            controller.transport.emit(_RX_WINDOW_CLOSED_TRANSITION)

        events, got_closed = service.send_and_wait_with_retries(
            bytes.fromhex("DDEEFF"), LP.OPC_CONFIG, send_fn, attempts=1
        )

        self.assertTrue(got_closed)
        self.assertEqual(len(events), 1)
        self.assertTrue(controller.dev.link_online)

    def test_send_and_wait_short_circuits_when_window_does_not_close(self):
        """Regression: unicast ACK arrives but gateway never emits WINDOW_CLOSED.

        Before the ``stop_on_match`` fix this call would block the full
        ``timeout_s`` even though the expected reply arrived immediately,
        producing a bogus "No ACK_OK ..." warning in production. The call must
        now return in <1 s when the match is found.
        """
        import time

        controller = FakeController()
        service = GatewayService(controller)

        def send_fn():
            # Simulate the node ACK landing ~20 ms after TX -- but never
            # emit EV_RX_WINDOW_CLOSED.
            controller.transport.emit(
                {
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_SET_GROUP,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                }
            )

        t0 = time.monotonic()
        events, completed = service.send_and_wait_with_retries(
            bytes.fromhex("DDEEFF"), LP.OPC_SET_GROUP, send_fn,
            attempts=1, per_attempt_timeout_s=5.0,
        )
        elapsed = time.monotonic() - t0

        self.assertEqual(len(events), 1)
        # Phase B: the second tuple element now means "the wait completed",
        # not "the gateway closed its RX window". Registry-based match always
        # returns True on success.
        self.assertTrue(completed)
        self.assertLess(elapsed, 1.0, f"short-circuit took {elapsed:.3f}s")
        self.assertTrue(controller.dev.link_online)

    def test_handle_ack_applies_pending_config(self):
        controller = FakeController()
        service = GatewayService(controller)
        controller._pending_config["DDEEFF"] = {"option": 0x04, "data0": 1}

        service.handle_ack_event(
            {
                "sender3": bytes.fromhex("DDEEFF"),
                "ack_of": LP.OPC_CONFIG,
                "ack_status": 0,
                "ack_seq": 7,
                "host_rssi": -40,
                "host_snr": 6,
            }
        )

        self.assertTrue(controller.dev.ack_ok())
        self.assertEqual(controller.applied, [(controller.dev, 0x04, 1)])

    def test_pending_window_closed_marks_device_offline(self):
        controller = FakeController()
        service = GatewayService(controller)
        # Stage 2 Part 3: legacy slot is keyed by ``None``. The
        # pending_window_closed event we drive below has no
        # ``gateway_id`` tag (mirroring the pre-Part-3 single-gateway
        # path) so the lookup falls through to the legacy slot.
        controller._pending_expect[None] = {
            "dev": controller.dev,
            "rule": type("Rule", (), {"name": "STATUS"})(),
            "opcode7": LP.OPC_STATUS,
            "sender_last3": "DDEEFF",
            "gateway_id": None,
        }

        service.pending_window_closed(dict(_RX_WINDOW_CLOSED_TRANSITION))

        self.assertFalse(controller.dev.link_online)
        self.assertEqual(controller.dev.link_error, "Missing reply (STATUS)")
        # Stage 2 Part 3: the CAS-clear drops the matching slot from
        # the per-gateway dict — the dict itself stays (now empty).
        self.assertEqual(controller._pending_expect, {})

    def test_send_stream_passes_raw_payload_to_transport(self):
        controller = FakeController()
        service = GatewayService(controller)

        def emit_ack_and_close():
            controller.transport.emit(
                {
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_STREAM,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                }
            )
            controller.transport.emit(_RX_WINDOW_CLOSED_TRANSITION)

        # Phase 2 (Option D): send_stream uses send_and_match directly with
        # a structured PendingMatcher. Wrap send_fn to emit the ACK
        # synchronously so the matcher hits ``expected_count`` on the spot.
        original_match = service.send_and_match

        # Stage 3 Part C: ``send_and_match`` now accepts an explicit
        # ``transport`` kwarg so multi-network call sites can route
        # through a specific transport. Mirror the new signature
        # (**kwargs is forward-compatible with future additions).
        def wrapped_match(send_fn, matcher, **kwargs):
            def wrapped_send():
                send_fn()
                emit_ack_and_close()
            return original_match(wrapped_send, matcher, **kwargs)

        service.send_and_match = wrapped_match

        result = service.send_stream(b"\x01\x02\x03", device=controller.dev, retries=0)

        self.assertEqual(result, {"expected": 1, "acked": 1, "silent": []})
        self.assertEqual(
            controller.transport.sent_stream,
            [{"recv3": bytes.fromhex("DDEEFF"), "payload": b"\x01\x02\x03"}],
        )

    def test_send_stream_to_group_skips_offline_members(self):
        # A broadcast stream to a group must only wait for ACKs from ONLINE
        # members — an offline device can't ACK, and chasing it would burn
        # the retry budget on every frame (the startblock pushes 8 frames).
        controller = FakeController()
        online = controller.dev  # AABBCCDDEEFF -> last3 DDEEFF
        online.groupId = 7
        online.link_online = True
        offline = RL_Device("001122334455", 1, "Offline")  # last3 334455
        offline.groupId = 7
        offline.link_online = False
        controller.device_repository.append(offline)
        service = GatewayService(controller)

        captured = {}
        original_match = service.send_and_match

        def wrapped_match(send_fn, matcher, **kwargs):
            captured["sender_filter"] = set(matcher.sender_filter or [])

            def wrapped_send():
                send_fn()
                controller.transport.emit({
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_STREAM,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                })
            return original_match(wrapped_send, matcher, **kwargs)

        service.send_and_match = wrapped_match

        result = service.send_stream(b"\x01\x02", groupId=7, retries=2)

        # Only the online member is awaited, and it ACKs on the first attempt.
        self.assertEqual(result, {"expected": 1, "acked": 1, "silent": []})
        self.assertIn(bytes.fromhex("DDEEFF"), captured["sender_filter"])
        # The offline member's last3 is never chased.
        self.assertNotIn(bytes.fromhex("334455"), captured["sender_filter"])
        # One frame went out (no per-offline retransmits).
        self.assertEqual(len(controller.transport.sent_stream), 1)

    def test_send_stream_to_all_offline_group_falls_back_to_full_population(self):
        # When NO member is online, fall back to the full group so the
        # broadcast still fires once (a present-but-not-yet-seen device).
        controller = FakeController()
        controller.dev.groupId = 7
        controller.dev.link_online = False
        service = GatewayService(controller)

        original_match = service.send_and_match

        def wrapped_match(send_fn, matcher, **kwargs):
            def wrapped_send():
                send_fn()  # no ACK — device is offline
            return original_match(wrapped_send, matcher, **kwargs)

        service.send_and_match = wrapped_match

        result = service.send_stream(b"\x01\x02", groupId=7, retries=0)

        # The lone (offline) member is still targeted so the broadcast fires.
        self.assertEqual(result["expected"], 1)
        self.assertEqual(len(controller.transport.sent_stream), 1)

    def test_send_stream_does_not_repeat_when_nobody_is_online(self):
        # Bench, 2026-12-28: two start blocks were switched off, and every slot
        # went out three times. The radio was busy for 29 s after a heat change.
        for link_online, frames in ((False, 1), (True, 3)):
            for target in ("group", "expected_devices", "device"):
                with self.subTest(link_online=link_online, target=target):
                    controller = FakeController()
                    controller.dev.groupId = 7
                    controller.dev.link_online = link_online
                    service = GatewayService(controller)
                    # Nobody answers; do not wait for it in the test.
                    service.send_and_match = lambda send_fn, _matcher, **_kw: (
                        send_fn(), ([], "no_reply")
                    )[1]

                    result = service.send_stream(b"\x01\x02", **{
                        "group": {"groupId": 7},
                        "expected_devices": {
                            "groupId": 7, "expected_devices": [controller.dev],
                        },
                        "device": {"device": controller.dev},
                    }[target])

                    self.assertEqual(len(controller.transport.sent_stream), frames)
                    self.assertEqual((result["expected"], result["acked"], len(result["silent"])), (1, 0, 1))

    def test_send_stream_expected_devices_scopes_ack_set(self):
        # A group broadcast with an explicit expected_devices set waits ONLY
        # for those devices — other online group members (e.g. a non-startblock
        # node) are ignored, even though the broadcast physically reaches them.
        controller = FakeController()
        startblock = controller.dev  # AABBCCDDEEFF -> DDEEFF
        startblock.groupId = 7
        startblock.link_online = True
        other = RL_Device("001122334455", 1, "Other")  # online group member, last3 334455
        other.groupId = 7
        other.link_online = True
        controller.device_repository.append(other)
        service = GatewayService(controller)

        captured = {}
        original_match = service.send_and_match

        def wrapped_match(send_fn, matcher, **kwargs):
            captured["sender_filter"] = set(matcher.sender_filter or [])

            def wrapped_send():
                send_fn()
                controller.transport.emit({
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_STREAM,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                })
            return original_match(wrapped_send, matcher, **kwargs)

        service.send_and_match = wrapped_match

        result = service.send_stream(
            b"\x01\x02", groupId=7, retries=2, expected_devices=[startblock],
        )

        self.assertEqual(result, {"expected": 1, "acked": 1, "silent": []})
        # Only the listed device is awaited; the other online member is not.
        self.assertIn(bytes.fromhex("DDEEFF"), captured["sender_filter"])
        self.assertNotIn(bytes.fromhex("334455"), captured["sender_filter"])

    def test_identify_reply_restores_stored_group_for_known_device(self):
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
                "host_rssi": -50,
                "host_snr": 8,
            }
        )
        service._join_auto_restore_workers(timeout=2.0)

        self.assertEqual(controller.dev.groupId, 3)
        # Plan P2-6: async worker calls setNodeGroupId with wait_for_ack=True
        self.assertEqual(controller.group_assignments, [("AABBCCDDEEFF", 3, True, True)])

    def test_identify_stamps_device_network_from_receiving_gateway_when_missing(self):
        # Multi-gateway routing fix: an RF device with no network binding
        # must adopt the network of the gateway that heard it, so the
        # auto-restore SET_GROUP (and every later unicast) routes via THAT
        # gateway instead of falling back to the primary transport.
        controller = FakeController()
        controller.transport.network_id = "net-track"
        controller.dev.network_id = None
        controller.dev.groupId = 3
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 0,
            "caps": 1,
            "version": 7,
            "gateway_id": "TEST-GW",
        })
        service._join_auto_restore_workers(timeout=2.0)

        self.assertEqual(controller.dev.network_id, "net-track")
        # The device's group adopts the same network so GROUP-broadcast
        # routing resolves to the right gateway too — reconcile is invoked
        # with the device's stored groupId (3).
        self.assertEqual(controller.reconciled_groups, [3])

    def test_identify_stamp_skips_group_reconcile_when_already_bound(self):
        # No stamping → no group reconcile (the device already has a network).
        controller = FakeController()
        controller.transport.network_id = "net-track"
        controller.dev.network_id = "net-track"
        controller.dev.groupId = 0
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 0,
            "caps": 1,
            "version": 7,
            "gateway_id": "TEST-GW",
        })

        self.assertEqual(controller.reconciled_groups, [])

    def test_identify_follows_the_device_to_the_answering_network(self):
        # A device announcing itself on a gateway bound to a *different*
        # network is moved there. The hardware is the authority: it is
        # provably transmitting on that radio right now, whatever the
        # record says. Keeping the stale binding (the previous behaviour)
        # left every unicast routed at a network that cannot reach the
        # device, so it stayed "offline" while answering every discovery.
        controller = FakeController()
        controller.transport.network_id = "net-track"
        controller.dev.network_id = "net-other"
        controller.dev.groupId = 0  # == reported, so no auto-restore noise
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 0,
            "caps": 1,
            "version": 7,
            "gateway_id": "TEST-GW",
        })

        self.assertEqual(controller.dev.network_id, "net-track")
        note = controller.dev.network_change_note
        assert note is not None
        self.assertEqual(note["from_network_id"], "net-other")
        self.assertEqual(note["to_network_id"], "net-track")
        # Group 0 is the Unconfigured bucket — nothing to leave.
        self.assertIsNone(note["left_group_id"])

    def test_identify_move_drops_a_group_that_belongs_to_the_old_network(self):
        """Groups are network-scoped. A device that changes network cannot
        stay in a group of the old one without making that group span two
        networks and breaking group-broadcast routing."""
        controller = FakeController()
        controller.transport.network_id = "net-track"
        controller.dev.network_id = "net-other"
        controller.dev.groupId = 2
        controller._group_repository = GroupRepository([
            _FakeGroup(group_id=0, name="Unconfigured", network_id=None),
            _FakeGroup(group_id=1, name="PitLane", network_id="net-eth"),
            _FakeGroup(group_id=2, name="Startblocks", network_id="net-other"),
        ])
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 2,
            "caps": 1,
            "version": 7,
            "gateway_id": "TEST-GW",
        })

        self.assertEqual(controller.dev.network_id, "net-track")
        self.assertEqual(controller.dev.groupId, 0)
        note = controller.dev.network_change_note
        assert note is not None
        self.assertEqual(note["left_group_id"], 2)
        self.assertEqual(note["left_group_name"], "Startblocks")
        # The vacated group is re-derived from its remaining members.
        self.assertIn(2, controller.reconciled_groups)

    def test_identify_keeps_a_network_agnostic_group(self):
        """A group with no network of its own travels with the device."""
        controller = FakeController()
        controller.transport.network_id = "net-track"
        controller.dev.network_id = "net-other"
        controller.dev.groupId = 3
        controller._group_repository = GroupRepository([
            _FakeGroup(group_id=0, name="Unconfigured", network_id=None),
            _FakeGroup(group_id=1, name="a", network_id=None),
            _FakeGroup(group_id=2, name="b", network_id=None),
            _FakeGroup(group_id=3, name="Fresh", network_id=None),
        ])
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 3,
            "caps": 1,
            "version": 7,
            "gateway_id": "TEST-GW",
        })

        self.assertEqual(controller.dev.network_id, "net-track")
        self.assertEqual(controller.dev.groupId, 3)
        self.assertIsNone(controller.dev.network_change_note["left_group_id"])

    def test_identify_stamps_new_rf_device_network(self):
        controller = FakeController()
        controller.transport.network_id = "net-track"
        service = GatewayService(controller)

        service.on_transport_event({
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("001122334455"),
            "groupId": 5,
            "caps": 2,
            "version": 4,
            "gateway_id": "TEST-GW",
        })

        new_dev = controller.device_repository.get_by_addr("001122334455")
        self.assertIsNotNone(new_dev)
        self.assertEqual(new_dev.network_id, "net-track")

    def test_network_id_for_gateway_id_resolution(self):
        controller = FakeController()
        controller.transport.network_id = "net-track"  # ident_mac == "TEST-GW"
        service = GatewayService(controller)
        self.assertEqual(service._network_id_for_gateway_id("TEST-GW"), "net-track")
        self.assertIsNone(service._network_id_for_gateway_id("UNKNOWN-GW"))
        self.assertIsNone(service._network_id_for_gateway_id(None))
        # ETH ident encodes the network id inline (fallback when no matching
        # transport is attached).
        self.assertEqual(service._network_id_for_gateway_id("ETH:net-eth"), "net-eth")

    def test_identify_reply_with_reported_nonzero_group_does_not_auto_reassign_known_device(self):
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 3,
                "caps": 1,
                "version": 7,
            }
        )

        self.assertEqual(controller.dev.groupId, 3)
        self.assertEqual(controller.group_assignments, [])

    def test_identify_reply_adds_unknown_device_with_reported_group_without_assignment(self):
        controller = FakeController()
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("001122334455"),
                "groupId": 3,
                "caps": 2,
                "version": 4,
            }
        )

        new_dev = controller.device_repository.get_by_addr("001122334455")
        self.assertIsNotNone(new_dev)
        self.assertEqual(new_dev.groupId, 3)
        self.assertEqual(controller.group_assignments, [])

    def test_identify_reply_with_group_zero_keeps_unknown_device_unconfigured(self):
        controller = FakeController()
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("001122334455"),
                "groupId": 0,
                "caps": 2,
                "version": 4,
            }
        )

        new_dev = controller.device_repository.get_by_addr("001122334455")
        self.assertIsNotNone(new_dev)
        self.assertEqual(new_dev.groupId, 0)
        self.assertEqual(controller.group_assignments, [])

    def test_identify_reply_group_zero_is_deduplicated_for_known_device(self):
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        ev = {
            "opc": LP.OPC_DEVICES,
            "reply": "IDENTIFY_REPLY",
            "mac6": bytes.fromhex("AABBCCDDEEFF"),
            "groupId": 0,
            "caps": 1,
            "version": 7,
        }

        service.on_transport_event(ev)
        service.on_transport_event(ev)
        service._join_auto_restore_workers(timeout=2.0)

        self.assertEqual(controller.group_assignments, [("AABBCCDDEEFF", 3, True, True)])

    def test_identify_reply_group_zero_waits_until_the_search_has_finished(self):
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        with service.hold_group_restores():
            service.on_transport_event(
                {
                    "opc": LP.OPC_DEVICES,
                    "reply": "IDENTIFY_REPLY",
                    "mac6": bytes.fromhex("AABBCCDDEEFF"),
                    "groupId": 0,
                    "caps": 1,
                    "version": 7,
                }
            )
            service._join_auto_restore_workers(timeout=2.0)
            self.assertEqual(controller.group_assignments, [])

        service._join_auto_restore_workers(timeout=2.0)
        self.assertEqual(controller.group_assignments, [("AABBCCDDEEFF", 3, True, True)])

    def test_identify_reply_group_zero_skips_invalid_stored_group(self):
        controller = FakeController()
        controller.dev.groupId = 9
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
            }
        )

        self.assertEqual(controller.dev.groupId, 0)
        self.assertEqual(controller.group_assignments, [])

    def test_send_and_match_exits_on_expected_count(self):
        """Collector returns immediately once ``expected_count`` is hit."""
        import time

        controller = FakeController()
        service = GatewayService(controller)

        def send_fn():
            for sender in (b"\x11\x11\x11", b"\x22\x22\x22"):
                controller.transport.emit(
                    {
                        "opc": LP.OPC_ACK,
                        "ack_of": LP.OPC_STREAM,
                        "ack_status": 0,
                        "sender3": sender,
                    }
                )

        matcher = PendingMatcher(
            sender_filter=None,
            expected_ack_of=int(LP.OPC_STREAM) & 0x7F,
            expected_count=2,
            idle_timeout_s=0.6,
            max_timeout_s=5.0,
        )
        t0 = time.monotonic()
        replies, reason = service.send_and_match(send_fn, matcher)
        elapsed = time.monotonic() - t0

        self.assertEqual(len(replies), 2)
        self.assertEqual(reason, "count")
        self.assertLess(elapsed, 0.2, f"expected-count early-exit took {elapsed:.3f}s")

    def test_send_and_match_terminates_on_idle_after_partial_replies(self):
        """Idle-timeout: after last match + idle window, return even without expected."""
        import threading
        import time

        controller = FakeController()
        service = GatewayService(controller)

        def send_fn():
            # Emit 2 late replies, but not the 3rd expected one. The idle
            # window (120 ms here for test speed) should terminate the wait.
            def late():
                for sender in (b"\x11\x11\x11", b"\x22\x22\x22"):
                    time.sleep(0.02)
                    controller.transport.emit(
                        {
                            "opc": LP.OPC_ACK,
                            "ack_of": LP.OPC_STREAM,
                            "ack_status": 0,
                            "sender3": sender,
                        }
                    )
            threading.Thread(target=late, daemon=True).start()

        matcher = PendingMatcher(
            sender_filter=None,
            expected_ack_of=int(LP.OPC_STREAM) & 0x7F,
            expected_count=3,  # 3 expected but only 2 arrive
            idle_timeout_s=0.12,
            max_timeout_s=5.0,
        )
        t0 = time.monotonic()
        replies, reason = service.send_and_match(send_fn, matcher)
        elapsed = time.monotonic() - t0

        self.assertEqual(len(replies), 2)
        self.assertEqual(reason, "idle")
        # Last arrival at ~0.04 s + 0.12 s idle ~= 0.16 s, well under max.
        self.assertLess(elapsed, 0.5, f"idle termination took {elapsed:.3f}s")

    def test_send_and_match_hits_hard_ceiling_when_no_reply(self):
        """No reply at all: return after ``max_timeout_s``, not earlier."""
        import time

        controller = FakeController()
        service = GatewayService(controller)

        def send_fn():
            pass  # no emissions

        matcher = PendingMatcher(
            sender_filter=None,
            expected_count=2**31,  # idle-only termination
            idle_timeout_s=0.6,
            max_timeout_s=0.15,
        )
        t0 = time.monotonic()
        replies, reason = service.send_and_match(send_fn, matcher)
        elapsed = time.monotonic() - t0

        self.assertEqual(replies, [])
        self.assertEqual(reason, "no_reply")
        # Should respect the ceiling approximately.
        self.assertGreaterEqual(elapsed, 0.10)
        self.assertLess(elapsed, 0.6)

    def test_post_match_settle_delay_off_by_default(self):
        """Default is 0.0 -- the earlier LBT/CAD hypothesis was wrong.

        Kept as an optional knob in case a future diagnostic wants it.
        """
        import time

        controller = FakeController()
        service = GatewayService(controller)
        self.assertEqual(service.post_match_settle_s, 0.0)

        def send_fn():
            controller.transport.emit(
                {
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_SET_GROUP,
                    "ack_status": 0,
                    "sender3": bytes.fromhex("DDEEFF"),
                }
            )

        t0 = time.monotonic()
        service.send_and_wait_with_retries(
            bytes.fromhex("DDEEFF"), LP.OPC_SET_GROUP, send_fn,
            attempts=1, per_attempt_timeout_s=2.0,
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.1)

    def test_compute_collect_max_timeout_scales_and_clamps(self):
        f = GatewayService.compute_collect_max_timeout
        self.assertAlmostEqual(f(0), 1.0)
        self.assertAlmostEqual(f(4), 1.0 + 4 * 0.15, places=5)
        self.assertAlmostEqual(f(100, ceiling_s=3.5), 3.5)  # clamped

    def test_auto_restore_marks_device_offline_when_ack_times_out(self):
        """Plan P2-6: async worker calls mark_offline if SET_GROUP returns False."""
        controller = FakeController()
        controller.dev.groupId = 3
        # Override setNodeGroupId to simulate an ACK timeout.
        def _no_ack(dev, forceSet=False, wait_for_ack=True):
            controller.group_assignments.append((dev.addr, dev.groupId, forceSet, wait_for_ack))
            return False
        controller.setNodeGroupId = _no_ack
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
            }
        )
        service._join_auto_restore_workers(timeout=2.0)

        self.assertFalse(controller.dev.link_online)
        self.assertEqual(controller.dev.link_error, "Auto-restore SET_GROUP timeout")


class SendAndWaitWithRetriesTests(unittest.TestCase):
    """Coverage for the bounded-retry helper added in the rf-timing batch.

    The helper composes ``send_and_wait_for_reply`` in a loop with a
    short per-attempt timeout (``rf_timing.UNICAST_ATTEMPT_TIMEOUT_S``)
    and a bounded retry count (``rf_timing.UNICAST_MAX_ATTEMPTS``).
    The pre-batch shape was a single 8 s wait with no retries; this
    helper is what callers (``setNodeGroupId``, ``send_config``) now
    use to absorb transient packet loss.
    """

    def test_first_attempt_success_returns_immediately(self):
        import time

        controller = FakeController()
        service = GatewayService(controller)
        recv3 = bytes.fromhex("DDEEFF")
        attempts = []

        def send_fn():
            attempts.append(time.monotonic())
            controller.transport.emit({
                "opc": LP.OPC_ACK,
                "ack_of": LP.OPC_SET_GROUP,
                "ack_status": 0,
                "sender3": recv3,
            })

        t0 = time.monotonic()
        events, ok = service.send_and_wait_with_retries(
            recv3, LP.OPC_SET_GROUP, send_fn,
        )
        elapsed = time.monotonic() - t0

        self.assertTrue(ok)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(attempts), 1, "should not retry on success")
        self.assertLess(elapsed, 1.0, f"first-attempt success took {elapsed:.3f}s")

    def test_retries_until_success(self):
        import time

        controller = FakeController()
        service = GatewayService(controller)
        recv3 = bytes.fromhex("DDEEFF")
        call_count = [0]

        def send_fn():
            call_count[0] += 1
            # Only the second call gets an ACK; first is a silent timeout.
            if call_count[0] >= 2:
                controller.transport.emit({
                    "opc": LP.OPC_ACK,
                    "ack_of": LP.OPC_SET_GROUP,
                    "ack_status": 0,
                    "sender3": recv3,
                })

        t0 = time.monotonic()
        events, ok = service.send_and_wait_with_retries(
            recv3, LP.OPC_SET_GROUP, send_fn,
            attempts=3,
            per_attempt_timeout_s=0.2,
            retry_delay_s=0.05,
        )
        elapsed = time.monotonic() - t0

        self.assertTrue(ok)
        self.assertEqual(len(events), 1)
        self.assertEqual(call_count[0], 2, "should retry once before success")
        # First-attempt timeout (~0.2s) + retry_delay (~0.05s) + match.
        self.assertGreater(elapsed, 0.2)
        self.assertLess(elapsed, 1.0, f"retry-then-match took {elapsed:.3f}s")

    def test_all_attempts_timeout_returns_false(self):
        import time

        controller = FakeController()
        service = GatewayService(controller)
        recv3 = bytes.fromhex("DDEEFF")
        call_count = [0]

        def send_fn():
            call_count[0] += 1
            # Never emit a matching ACK — every attempt times out.

        t0 = time.monotonic()
        events, ok = service.send_and_wait_with_retries(
            recv3, LP.OPC_SET_GROUP, send_fn,
            attempts=3,
            per_attempt_timeout_s=0.1,
            retry_delay_s=0.05,
        )
        elapsed = time.monotonic() - t0

        self.assertFalse(ok)
        self.assertEqual(events, [])
        self.assertEqual(call_count[0], 3, "should exhaust all attempts")
        # 3 × 0.1s timeout + 2 × 0.05s delay = ~0.4s. Allow generous slack.
        self.assertGreater(elapsed, 0.3)
        self.assertLess(elapsed, 2.0, f"all-timeout took {elapsed:.3f}s")

    def test_attempts_param_overrides_default(self):
        controller = FakeController()
        service = GatewayService(controller)
        recv3 = bytes.fromhex("DDEEFF")
        call_count = [0]

        def send_fn():
            call_count[0] += 1

        _, ok = service.send_and_wait_with_retries(
            recv3, LP.OPC_SET_GROUP, send_fn,
            attempts=1,
            per_attempt_timeout_s=0.05,
        )

        self.assertFalse(ok)
        self.assertEqual(call_count[0], 1, "attempts=1 means no retries")

    def test_wait_for_identify_resolves_when_identify_arrives(self):
        """N2: an IDENTIFY_REPLY for the waiting MAC must release the
        wait. Order doesn't matter — the event-set inside the handler
        and the ``wait`` call can race, the Event-based gate must
        handle both orders."""
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        # Identify already-arrived case (set before wait).
        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
            }
        )
        service._join_auto_restore_workers(timeout=2.0)
        self.assertTrue(service.wait_for_identify("AABBCCDDEEFF", timeout_s=0.1))
        self.assertTrue(service.wait_for_identify("aa:bb:cc:dd:ee:ff", timeout_s=0.1),
                        "MAC key normalisation should strip separators")

    def test_clear_identify_forgets_past_event(self):
        """After ``clear_identify``, a fresh ``wait_for_identify``
        must time out — otherwise an OTA-restart could be released
        by an identify event from a previous reboot."""
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
            }
        )
        service._join_auto_restore_workers(timeout=2.0)
        service.clear_identify("AABBCCDDEEFF")
        self.assertFalse(service.wait_for_identify("AABBCCDDEEFF", timeout_s=0.05))

    def test_wait_for_auto_restore_blocks_until_worker_done(self):
        """N3: a pending auto-restore worker for a MAC must keep
        ``wait_for_auto_restore`` blocked until the worker finishes.
        ``FakeController.setNodeGroupId`` returns immediately, so the
        wait should complete in well under the timeout."""
        controller = FakeController()
        controller.dev.groupId = 3
        service = GatewayService(controller)

        # Trigger the auto-restore by emitting an IDENTIFY_REPLY with
        # groupId=0 for the known device. The worker will run
        # ``setNodeGroupId`` and complete.
        service.on_transport_event(
            {
                "opc": LP.OPC_DEVICES,
                "reply": "IDENTIFY_REPLY",
                "mac6": bytes.fromhex("AABBCCDDEEFF"),
                "groupId": 0,
                "caps": 1,
                "version": 7,
            }
        )

        # The wait must succeed within a few seconds — the worker
        # only calls a synchronous FakeController.setNodeGroupId.
        import time
        t0 = time.monotonic()
        ok = service.wait_for_auto_restore("AABBCCDDEEFF", timeout_s=5.0)
        elapsed = time.monotonic() - t0

        self.assertTrue(ok)
        self.assertLess(elapsed, 5.0)
        # Confirm the worker actually ran.
        self.assertEqual(controller.group_assignments,
                         [("AABBCCDDEEFF", 3, True, True)])

    def test_wait_for_auto_restore_returns_true_when_no_worker_inflight(self):
        """No worker has ever been spawned for this MAC → the wait
        must short-circuit to True instead of blocking on a missing
        future."""
        controller = FakeController()
        service = GatewayService(controller)
        self.assertTrue(service.wait_for_auto_restore("123456789ABC", timeout_s=0.1))

    def test_status_reply_from_correct_gateway_marks_online(self):
        """STATUS_REPLY whose ``gateway_id`` matches the device's bound
        transport ident_mac promotes link_online — baseline for the
        cross-net guard below."""
        controller = FakeController()
        service = GatewayService(controller)
        controller.dev.link_online = False

        service.on_transport_event({
            "opc": LP.OPC_STATUS,
            "reply": "STATUS_REPLY",
            "sender3": bytes.fromhex("DDEEFF"),
            "gateway_id": controller.transport.ident_mac,
            "flags": 0,
            "configByte": 0,
            "effectId": 0,
            "brightness": 0,
            "vbat_mV": 0,
            "node_rssi": -60,
            "node_snr": 7,
            "host_rssi": -60,
            "host_snr": 7,
        })

        self.assertTrue(controller.dev.link_online)

    def test_status_reply_from_foreign_gateway_marks_offline(self):
        """STATUS_REPLY whose ``gateway_id`` differs from the device's
        bound transport ident_mac is a cross-network heartbeat —
        typically a node still on its old radio mid-migration. Promote
        offline instead of online so the UI tells the truth."""
        controller = FakeController()
        service = GatewayService(controller)
        # Bind the device to a transport whose ident_mac is GW-A; the
        # incoming STATUS_REPLY claims gateway_id GW-B.
        controller.transport.ident_mac = "GW-A"
        controller.dev.link_online = True  # pretend a previous frame promoted us

        service.on_transport_event({
            "opc": LP.OPC_STATUS,
            "reply": "STATUS_REPLY",
            "sender3": bytes.fromhex("DDEEFF"),
            "gateway_id": "GW-B",
            "flags": 0,
            "configByte": 0,
            "effectId": 0,
            "brightness": 0,
            "vbat_mV": 0,
            "node_rssi": -60,
            "node_snr": 7,
            "host_rssi": -60,
            "host_snr": 7,
        })

        self.assertFalse(controller.dev.link_online)


class SendConfigOutcomeTests(unittest.TestCase):
    """Without waiting for an ACK, the outcome of the send is all there is."""

    def _send(self, outcome):
        controller = FakeController()
        controller.transport.send_config = lambda **kwargs: outcome
        return GatewayService(controller).send_config(
            0x81, data0=1, recv3=bytes.fromhex("DDEEFF"),
        )

    def test_refused_message_is_returned_with_its_reason(self):
        result = self._send(SendOutcome.rejected(TX_REJECT_TXPENDING))
        self.assertFalse(result)
        self.assertEqual(result.reason_name, "txPending")

    def test_sent_message_is_truthy(self):
        self.assertTrue(self._send(SendOutcome.success()))


if __name__ == "__main__":
    unittest.main()
