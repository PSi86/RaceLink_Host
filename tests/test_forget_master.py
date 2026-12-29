"""A node that is told to forget its gateway can be taken over by another one.

The simulated nodes keep to the rules of the firmware (``senderAllowed`` and the
handler of ``OPC_CONFIG`` in ``racelink_wled.cpp``): they learn their gateway
from ``SET_GROUP``, ignore every other one from then on, confirm every option
and act only on those they know.
"""

from __future__ import annotations

from racelink.transport import LP
from racelink.transport.gateway_serial import SendOutcome

from .test_group_restore import GW_A, NODE_1, NODE_2, wait_for
from .test_progress import ProgressRadio
from .test_stable_group_numbers import StableGroupNumbers

GW_NEW = "AA11BB22CC09"


class PairedRadio(ProgressRadio):
    """``paired``: MAC to the gateway the node listens to, ``None`` if to all."""

    def __init__(self, ident, nodes):
        super().__init__(ident, nodes)
        self.paired = {mac: ident for mac in nodes}
        self.deaf_to = set()  # options whose message gets lost
        self.unconfirmed = set()  # options whose confirmation gets lost

    def _heard_by(self, recv3):
        return next((m for m in self.nodes if bytes.fromhex(m)[-3:] == bytes(recv3)), None)

    def send_get_devices(self, recv3=b"\xFF\xFF\xFF", group_id=0, flags=0):
        self.sent.append(("devices", group_id))
        for mac, group in self.nodes.items():
            if self.paired[mac] in (None, self.ident_mac) and group_id in (group, 255):
                self._later(self._identify(mac))
        return SendOutcome.success()

    def send_get_status(self, *args, **kwargs):
        everyone = self.nodes
        self.nodes = {m: g for m, g in everyone.items() if self.paired[m] == self.ident_mac}
        try:
            return super().send_get_status(*args, **kwargs)
        finally:
            self.nodes = everyone

    def send_set_group(self, recv3, group_id):
        mac = self._heard_by(recv3)
        if mac and self.paired[mac] not in (None, self.ident_mac):
            self.sent.append(("set_group", None, group_id))
            return SendOutcome.success()
        if mac and not self.lose_set_group:
            self.paired[mac] = self.ident_mac
        return super().send_set_group(recv3, group_id)

    def send_config(self, recv3, option, data0=0, **_data):
        self.sent.append(("config", option, data0))
        mac = self._heard_by(recv3)
        if mac and self.paired[mac] == self.ident_mac and option not in self.deaf_to:
            if option not in self.unconfirmed:
                self._later({
                    "opc": LP.OPC_ACK, "reply": "ACK", "ack_of": LP.OPC_CONFIG,
                    "ack_status": 0, "sender3": bytes(recv3),
                })
            if option == 0x02:
                self.paired[mac] = None
        return SendOutcome.success()


class ForgetMasterTests(StableGroupNumbers):
    def attach(self, nodes):
        radio = PairedRadio(GW_A, nodes)
        self.host._attach_transport(radio)
        return radio

    def forget(self, mac=NODE_1, option=0x02):
        self.ok("/api/config", mac=mac, option=option, data0=1)
        return self.finished()

    def test_the_node_is_as_after_switching_it_on(self):
        """Both numbers: 0x80 is the one the page sent until now."""
        radio = self.attach({NODE_1: 5, NODE_2: 5})
        for mac, option in ((NODE_1, 0x02), (NODE_2, 0x80)):
            with self.subTest(option=hex(option)):
                dev = self.device(mac, 5)
                self.assertEqual(self.forget(mac, option)["state"], "done")
                self.assertEqual((radio.nodes[mac], radio.paired[mac]), (0, None))
                # The host keeps the group, and says that the node is not in it.
                self.assertEqual((dev.groupId, dev.group_pending), (5, True))

    def test_it_is_not_shown_as_online(self):
        """With the MAC filter on it does not answer any more. Without it, it does."""
        self.attach({NODE_1: 5, NODE_2: 5})
        for mac, filter_on in ((NODE_1, 1), (NODE_2, 0)):
            dev = self.device(mac, 5)
            dev.configByte = filter_on
            self.forget(mac)
            self.assertEqual(dev.link_online, not filter_on)

    def test_the_next_gateway_gives_it_its_group_back(self):
        dev = self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        self.forget()
        self.host._close_all_transports()
        self.net_a.gateway_mac = GW_NEW
        new = PairedRadio(GW_NEW, radio.nodes)
        new.paired = dict(radio.paired)
        self.host.group_restore_service.start()
        self.host._attach_transport(new)
        self.assertTrue(wait_for(lambda: new.nodes[NODE_1] == 5 and not dev.group_pending), new.sent)
        self.assertEqual(new.paired[NODE_1], GW_NEW)

    def test_a_silent_node_stays_as_it_is(self):
        dev = self.device(NODE_1, 5)
        radio = self.attach({})
        task = self.forget()
        self.assertEqual((task["state"], dev.groupId), ("error", 5))
        self.assertIn("did not answer", task["last_error"])
        self.assertNotIn("config", [m[0] for m in radio.sent])
        # Only the answer may have been lost, so the group is in question.
        self.assertTrue(dev.group_pending)

    def test_a_node_that_has_not_forgotten_gets_its_group_back(self):
        """Without a group and paired it would react to nothing, and no other
        gateway would find it either."""
        dev = self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        for lost in (radio.deaf_to, radio.unconfirmed):
            with self.subTest("message" if lost is radio.deaf_to else "confirmation"):
                lost.add(0x02)
                task = self.forget()
                lost.clear()
                self.assertEqual(task["state"], "error")
                self.assertIn("still belongs to its gateway", task["last_error"])
                self.assertEqual((radio.nodes[NODE_1], radio.paired[NODE_1]), (5, GW_A))
                self.assertFalse(dev.group_pending)

    def test_a_device_the_host_does_not_know(self):
        radio = self.attach({NODE_1: 5})
        status, payload = self.post("/api/config", mac=NODE_1, option=0x02, data0=1)
        self.assertEqual((status, payload["ok"], radio.sent), (404, False, []))

    def test_without_a_gateway(self):
        self.device(NODE_1, 5)
        task = self.forget()
        self.assertEqual(task["state"], "error")
        self.assertIn("nothing was sent", task["last_error"])

    def test_release_of_a_whole_network(self):
        for mac in (NODE_1, NODE_2):
            self.device(mac, 5)
        radio = self.attach({NODE_1: 5, NODE_2: 5})
        self.api.request.get_json = lambda silent=True: {"forget_master": True}
        self.bp.routes[("/api/networks/<network_id>/clear-master-persist", ("POST",))]("net-a")
        self.assertEqual(self.finished()["result"]["cleared"], [NODE_1, NODE_2])
        self.assertEqual((radio.nodes, radio.paired), ({NODE_1: 0, NODE_2: 0}, {NODE_1: None, NODE_2: None}))

    def test_release_says_who_has_not_forgotten(self):
        self.device(NODE_1, 5)
        radio = self.attach({NODE_1: 5})
        radio.deaf_to.add(0x02)
        self.api.request.get_json = lambda silent=True: {"forget_master": True}
        self.bp.routes[("/api/networks/<network_id>/clear-master-persist", ("POST",))]("net-a")
        result = self.finished()["result"]
        self.assertEqual((result["ok"], result["cleared"], [f["mac"] for f in result["failed"]]), (False, [], [NODE_1]))
