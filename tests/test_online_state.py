"""When a device is shown as offline: after a request it has not answered, not while the host waits."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from racelink.services import rf_timing
from racelink.services.gateway_service import GatewayService
from racelink.transport import EV_STATE_CHANGED, GATEWAY_STATE_IDLE, GATEWAY_STATE_RX_WINDOW, LP
from racelink.transport.gateway_events import GATEWAY_STATE_TX

from .test_gateway_service import FakeController

NODE = bytes.fromhex("DDEEFF")


class OnlineStateTests(unittest.TestCase):
    def setUp(self):
        self.controller = FakeController()
        self.dev, self.radio = self.controller.dev, self.controller.transport
        self.service = GatewayService(self.controller)
        self.service.install_transport_hooks()
        self.dev.mark_online()
        patch = mock.patch.object(rf_timing, "ANSWER_OVERDUE_S", 0.1, create=True)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, opcode, *states):
        """One message to the device, and what the gateway says about itself meanwhile."""
        for listener in self.radio.tx_listeners:
            listener({"type": "TX_M2N", "opc": opcode, "recv3": NODE, "gateway_id": self.radio.ident_mac})
        for state in states:
            self.radio.emit({"type": EV_STATE_CHANGED, "state_byte": state, "state_metadata_ms": 0})

    def test_it_stays_online_while_the_host_waits(self):
        """The gateway is back in IDLE a few ms after a message, long before the answer. After a stream it opens a window."""
        for states in ((GATEWAY_STATE_TX, GATEWAY_STATE_IDLE), (GATEWAY_STATE_TX, GATEWAY_STATE_RX_WINDOW)):
            with self.subTest(states):
                self.dev.mark_online()
                self.ask(LP.OPC_CONFIG, *states)
                self.assertTrue(self.dev.link_online)

    def test_it_stays_online_after_a_setting_was_read(self):
        """It was offline from then on, until something else made it answer."""
        self.ask(LP.OPC_GET_CONFIG, GATEWAY_STATE_TX, GATEWAY_STATE_IDLE)
        self.radio.emit({"opc": LP.OPC_GET_CONFIG, "reply": "GET_CONFIG_REPLY", "sender3": NODE, "option": 5, "data0": 75})
        time.sleep(0.3)
        self.assertTrue(self.dev.link_online)

    def test_an_answer_to_a_read_brings_it_back_online(self):
        self.dev.mark_offline("Missing reply (STATUS)")
        self.radio.emit({"opc": LP.OPC_GET_CONFIG, "reply": "GET_CONFIG_REPLY", "sender3": NODE, "option": 5, "data0": 75})
        self.assertTrue(self.dev.link_online)

    def test_without_an_answer_it_is_offline(self):
        self.ask(LP.OPC_CONFIG, GATEWAY_STATE_TX, GATEWAY_STATE_IDLE)
        time.sleep(0.3)
        self.assertEqual((self.dev.link_online, self.dev.link_error), (False, "Missing reply (CONFIG)"))

    def test_an_answer_in_time_counts(self):
        self.ask(LP.OPC_CONFIG, GATEWAY_STATE_TX, GATEWAY_STATE_IDLE)
        self.radio.emit({"opc": LP.OPC_ACK, "reply": "ACK", "ack_of": LP.OPC_CONFIG, "ack_status": 0, "sender3": NODE})
        time.sleep(0.3)
        self.assertTrue(self.dev.link_online)

    def test_a_device_heard_since_is_there(self):
        """On a channel change it is asked again through another gateway."""
        self.ask(LP.OPC_RF_CONFIG)
        time.sleep(0.02)
        self.dev.mark_online()  # its answer came in on the other one
        time.sleep(0.3)
        self.assertTrue(self.dev.link_online)

    def test_only_the_last_attempt_is_judged(self):
        self.ask(LP.OPC_CONFIG)
        time.sleep(0.07)
        self.ask(LP.OPC_CONFIG)
        time.sleep(0.07)
        self.assertTrue(self.dev.link_online)
        time.sleep(0.2)
        self.assertFalse(self.dev.link_online)

    def test_silence_about_a_setting_says_nothing(self):
        """Older firmware does not answer when it does not know the setting."""
        for opcode in (LP.OPC_GET_CONFIG, LP.OPC_GET_RF_CONFIG):
            with self.subTest(opcode):
                self.ask(opcode, GATEWAY_STATE_TX, GATEWAY_STATE_IDLE)
                time.sleep(0.3)
                self.assertTrue(self.dev.link_online)

    def test_a_message_the_gateway_refused_says_nothing(self):
        self.ask(LP.OPC_CONFIG)
        for listener in self.radio.tx_listeners:
            listener({"type": "TX_OUTCOME", "opc": LP.OPC_CONFIG, "recv3": NODE, "outcome": "REJECTED",
                      "gateway_id": self.radio.ident_mac})
        time.sleep(0.3)
        self.assertTrue(self.dev.link_online)

    def test_after_the_last_attempt_it_is_offline_at_once(self):
        with mock.patch.object(rf_timing, "ANSWER_OVERDUE_S", 60, create=True):
            events, _ = self.service.send_and_wait_with_retries(
                NODE, LP.OPC_CONFIG, lambda: self.ask(LP.OPC_CONFIG), attempts=2, per_attempt_timeout_s=0.05,
                retry_delay_s=0)
        self.assertEqual((events, self.dev.link_online, self.dev.link_error), ([], False, "Missing reply (CONFIG)"))

    def test_pilots_that_were_not_confirmed(self):
        with mock.patch.object(rf_timing, "ANSWER_OVERDUE_S", 60, create=True):
            result = self.service.send_stream(b"\x01", device=self.dev, retries=0, timeout_s=0.05)
        self.assertEqual((result["silent"], self.dev.link_online), ([self.dev.addr], False))


if __name__ == "__main__":
    unittest.main()
