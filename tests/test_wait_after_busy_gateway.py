"""The time to answer starts when the message is out, not when the host wants to
send it: a gateway that is busy keeps the sender waiting."""

from __future__ import annotations

import threading
import time
import types
import unittest

from racelink.services.gateway_service import GatewayService
from racelink.services.pending_requests import PendingMatcher
from racelink.transport import LP

NODES = (b"\x01\x02\x03", b"\x04\x05\x06")


class BusyGateway:
    """Sends after ``busy_s``; its node answers ``answer_s`` after that."""

    def __init__(self, ident, node, busy_s, answer_s):
        self.ident_mac, self.node, self.busy_s, self.answer_s = ident, node, busy_s, answer_s
        self.listeners = []
        self.timers = []

    def add_listener(self, cb):
        self.listeners.append(cb)

    def _answer(self):
        for cb in list(self.listeners):
            cb({"opc": LP.OPC_ACK, "ack_of": LP.OPC_SET_GROUP, "sender3": self.node, "gateway_id": self.ident_mac})

    def send(self):
        time.sleep(self.busy_s)
        self.timers.append(threading.Timer(self.answer_s, self._answer))
        self.timers[-1].start()


class WaitAfterBusyGatewayTests(unittest.TestCase):
    def _service(self, *gateways):
        for gateway in gateways:
            self.addCleanup(lambda g=gateway: [t.join() for t in g.timers])
        service = GatewayService(types.SimpleNamespace(transport=gateways[0], transports=list(gateways)))
        service.on_transport_event = lambda ev: service._registry_for(self.registry).try_match(ev)
        service.install_transport_hooks = lambda transport=None: transport.add_listener(service.on_transport_event)
        return service

    def test_one_node(self):
        gateway = BusyGateway("GW", NODES[0], busy_s=0.4, answer_s=0.1)
        self.registry = "GW"
        events, reason = self._service(gateway).send_and_match(gateway.send, PendingMatcher(
            sender_filter=frozenset({NODES[0]}), expected_ack_of=LP.OPC_SET_GROUP, max_timeout_s=0.3))
        self.assertEqual((len(events), reason), (1, "count"))

    def test_the_limit_itself_stays(self):
        gateway = BusyGateway("GW", NODES[0], busy_s=0.1, answer_s=0.6)
        self.registry = "GW"
        started = time.monotonic()
        events, reason = self._service(gateway).send_and_match(gateway.send, PendingMatcher(
            sender_filter=frozenset({NODES[0]}), expected_ack_of=LP.OPC_SET_GROUP, max_timeout_s=0.3))
        self.assertEqual((events, reason), ([], "no_reply"))
        self.assertLess(time.monotonic() - started, 0.55)

    def test_the_first_gateway_has_its_answer_before_the_second_has_sent(self):
        gateways = (BusyGateway("A", NODES[0], 0, 0.05), BusyGateway("B", NODES[1], 0.5, 0.1))
        self.registry = None
        events, _reason = self._service(*gateways).send_broadcast_and_match(lambda t: t.send(), PendingMatcher(
            expected_ack_of=LP.OPC_SET_GROUP, expected_count=2, idle_timeout_s=0.3, max_timeout_s=2))
        self.assertEqual({ev["sender3"] for ev in events}, set(NODES))


if __name__ == "__main__":
    unittest.main()
