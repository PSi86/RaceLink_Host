"""Which gateways a message goes to, and what the host shows afterwards.

These messages have no answer. What the host can know is whether a gateway of
the right network has sent them.
"""

from __future__ import annotations

import unittest

from racelink.integrations.standalone._sim import RF_CONFIG_CHICANE
from racelink.services.sync_service import SyncService
from racelink.transport import LP
from racelink.transport.broadcast_target import BroadcastTarget
from racelink.transport.gateway_serial import SendOutcome

from . import test_group_restore as radio_tests
from .test_group_restore import GW_A, GW_B, NODE_1, NODE_2, NODE_3

BUSY = SendOutcome.rejected(LP.TX_REJECT_TXPENDING)
COLOUR = {"mode": 3, "brightness": 90}


class Gateway(radio_tests.Radio):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = []  # what the next messages bring, then success

    def _out(self, what, group=None):
        self.sent.append((what, group))
        return self.outcomes.pop(0) if self.outcomes else SendOutcome.success()

    def send_control(self, *, recv3, group_id, flags, **_fields):
        return self._out("control", group_id)

    def send_preset(self, *, recv3, group_id, flags, preset_id, brightness):
        return self._out("preset", group_id)

    def send_offset(self, *, recv3, group_id, mode, **_fields):
        return self._out("offset", group_id)

    def send_indicate(self, *, recv3, indicator_type, duration_sec):
        return self._out("indicate")

    def send_sync(self, *, recv3, ts24, brightness, flags=0):
        return self._out("sync")

    def send_stream(self, *, recv3, payload):
        self._out("stream")
        for mac in self.nodes:
            self._later({"opc": LP.OPC_ACK, "reply": "ACK", "ack_of": LP.OPC_STREAM, "ack_status": 0,
                         "sender3": bytes.fromhex(mac)[-3:]})
        return SendOutcome.success()


class TwoNetworks(radio_tests.HostWithRadio):
    def setUp(self):
        super().setUp()
        self.dev_a, self.dev_b = self.known(NODE_1, 1), self.known(NODE_2, 2, net="net-b")
        self.host.group_repository.list()[1].network_id = "net-a"
        self.host.group_repository.list()[2].network_id = "net-b"
        self.a = Gateway(GW_A, {NODE_1: 1})
        self.b = Gateway(GW_B, {NODE_2: 2}, RF_CONFIG_CHICANE)

    def start(self, *gateways):
        self.start_host(*gateways)
        self.assertTrue(self.host.group_restore_service.join())
        self.a.sent.clear()
        self.b.sent.clear()

    def replace_b_by_another_network(self):
        """Two gateways, but none for the network of group 2."""
        self.net_b.gateway_mac = "AA11BB22CC09"
        other = Gateway(GW_B, {}, RF_CONFIG_CHICANE)
        self.start(self.a, other)
        if self.host.transport_for_group(2) is not None:
            self.fail("the network of group 2 has a gateway after all")
        other.sent.clear()
        return other


class RoutingTests(TwoNetworks):
    def test_a_group_goes_to_the_gateway_of_its_network(self):
        self.start(self.a, self.b)
        self.assertTrue(self.host.control_service.send_control(targetGroup=2, params=COLOUR))
        self.assertEqual((self.a.sent, self.b.sent), ([], [("control", 2)]))
        self.assertEqual((self.dev_a.effectId, self.dev_b.effectId), (0, 3))

    def test_a_group_whose_network_has_no_gateway(self):
        other = self.replace_b_by_another_network()
        control = self.host.control_service
        shown = (self.dev_b.effectId, self.dev_b.presetId)
        for name, send in (
            ("control", lambda: control.send_control(targetGroup=2, params=COLOUR)),
            ("preset", lambda: control.send_wled_preset(targetGroup=2, params={"presetId": 4, "brightness": 90})),
            ("offset", lambda: control.send_offset(targetGroup=2, mode="none")),
        ):
            with self.subTest(name), self.assertLogs("racelink", "WARNING") as log:
                self.assertFalse(send())
                self.assertIn("'B'", "".join(log.output))
        stream = self.host.gateway_service.send_stream
        self.assertFalse(stream(b"\x01", groupId=2).get("acked"))
        self.assertFalse(stream(b"\x01", device=self.dev_b).get("acked"))
        self.assertEqual((self.a.sent, other.sent), ([], []))
        self.assertEqual((self.dev_b.effectId, self.dev_b.presetId), shown)

    def test_devices_without_a_group_are_in_every_network(self):
        self.dev_a.groupId = self.dev_b.groupId = 0
        self.a.nodes[NODE_1] = self.b.nodes[NODE_2] = 0
        self.start(self.a, self.b)
        self.assertTrue(self.host.control_service.send_control(targetGroup=0, params=COLOUR))
        self.assertEqual((self.a.sent, self.b.sent), ([("control", 0)],) * 2)
        self.a.sent.clear(), self.b.sent.clear()
        self.assertEqual(self.host.gateway_service.send_stream(b"\x01", groupId=0), {"expected": 2, "acked": 2, "silent": []})
        self.assertEqual((self.a.sent, self.b.sent), ([("stream", None)],) * 2)

    def test_every_device(self):
        self.start(self.a, self.b)
        self.assertTrue(self.host.control_service.send_control(targetGroup=255, params=COLOUR))
        self.assertEqual((self.a.sent, self.b.sent), ([("control", 255)],) * 2)

    def test_only_the_gateways_that_are_needed(self):
        self.dev_b.groupId = self.b.nodes[NODE_2] = 0
        self.start(self.a, self.b)
        self.assertTrue(self.host.control_service.send_control(targetGroup=0, params=COLOUR))
        self.assertEqual((self.a.sent, self.b.sent), ([], [("control", 0)]))

    def test_a_group_without_devices_is_no_failure(self):
        self.start(self.a, self.b)
        self.assertTrue(self.host.control_service.send_control(targetGroup=7, params=COLOUR))

    def test_shown_only_where_it_was_sent(self):
        self.dev_a.groupId = self.dev_b.groupId = 0
        self.a.nodes[NODE_1] = self.b.nodes[NODE_2] = 0
        self.start(self.a, self.b)
        self.b.outcomes = [SendOutcome.timeout()]
        self.assertFalse(self.host.control_service.send_control(targetGroup=0, params=COLOUR))
        self.assertEqual((self.dev_a.effectId, self.dev_b.effectId), (3, 0))

    def test_one_gateway_takes_everything(self):
        """No network has to be assigned then."""
        dev = self.known(NODE_3, 5, net=None)
        self.start(self.a)
        self.assertTrue(self.host.control_service.send_control(targetGroup=5, params=COLOUR))
        self.assertEqual((self.a.sent, dev.effectId), ([("control", 5)], 3))


class BusyTests(TwoNetworks):
    """The gateway sends its own SYNC every 30 s and refuses what comes then."""

    def setUp(self):
        super().setUp()
        self.start(self.a, self.b)

    def test_a_refused_message_is_repeated(self):
        control = self.host.control_service
        for name, send in (
            ("group", lambda: control.send_control(targetGroup=1, params=COLOUR)),
            ("device", lambda: control.send_control(targetDevice=self.dev_a, params=COLOUR)),
            ("preset", lambda: control.send_wled_preset(targetDevice=self.dev_a, params={"presetId": 4})),
            ("offset", lambda: control.send_offset(targetDevice=self.dev_a, mode="none")),
            ("locate", lambda: control.send_device_indicate(self.dev_a, 4, 5)),
            ("two networks", lambda: control.send_control(
                targetGroup=255, params=COLOUR, target=BroadcastTarget.all_attached(self.host))),
        ):
            with self.subTest(name):
                self.a.sent.clear()
                self.a.outcomes = [BUSY]
                self.assertTrue(send())
                self.assertEqual(len(self.a.sent), 2)

    def test_not_after_another_failure(self):
        self.a.outcomes = [SendOutcome.timeout()]
        self.assertFalse(self.host.control_service.send_control(targetGroup=1, params=COLOUR))
        self.assertEqual(len(self.a.sent), 1)

    def sync(self):
        return SyncService(self.host, self.host.gateway_service).send_sync(
            1, 0, trigger_armed=True, target=BroadcastTarget.all_attached(self.host))

    def test_a_refused_sync_is_sent_by_the_gateway_itself(self):
        self.a.outcomes = [BUSY]
        self.assertIs(self.sync(), True)
        self.assertEqual((self.a.sent, self.b.sent), ([("sync", None)],) * 2)

    def test_a_sync_that_was_not_sent(self):
        self.b.outcomes = [SendOutcome.usb_error("gone")]
        with self.assertLogs("racelink", "WARNING") as log:
            self.assertIs(self.sync(), False)
        self.assertIn(GW_B, "".join(log.output))


if __name__ == "__main__":
    unittest.main()
