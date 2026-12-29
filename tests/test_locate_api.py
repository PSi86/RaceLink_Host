"""``POST /api/devices/indicate`` says which devices the message did not go to."""

from __future__ import annotations

from racelink.transport.gateway_serial import SendOutcome

from .test_group_restore import GW_A, NODE_1, NODE_2, NODE_3
from .test_progress import ProgressRadio
from .test_stable_group_numbers import StableGroupNumbers


class LocateRadio(ProgressRadio):
    outcome = SendOutcome.success()

    def send_indicate(self, **_kw):
        return self.outcome


class LocateApiTests(StableGroupNumbers):
    def locate(self, *macs):
        return self.ok("/api/devices/indicate", macs=list(macs))

    def test_only_the_device_with_a_gateway_counts(self):
        self.device(NODE_1, 3)
        self.known(NODE_2, 4, net="net-b")
        self.host._attach_transport(LocateRadio(GW_A, {}))
        answer = self.locate(NODE_1, NODE_2, NODE_3)
        self.assertEqual((answer["ok"], answer["count"]), (True, 1))
        self.assertEqual(answer["failed"], [
            {"mac": NODE_2, "error": "no gateway for this device, nothing was sent"},
            {"mac": NODE_3, "error": "unknown device"},
        ])

    def test_without_a_gateway(self):
        self.device(NODE_1, 3)
        self.assertEqual(self.locate(NODE_1)["count"], 0)

    def test_the_gateway_refuses_it(self):
        self.device(NODE_1, 3)
        radio = LocateRadio(GW_A, {})
        radio.outcome = SendOutcome.usb_error("unplugged")
        self.host._attach_transport(radio)
        answer = self.locate(NODE_1)
        self.assertEqual((answer["count"], answer["failed"][0]["error"]), (0, "the gateway did not send the message"))
