"""The releases of nodes and gateways: read, compared with the host, and shown."""

from __future__ import annotations

import types
import unittest
from unittest import mock

from racelink.domain import release
from racelink.domain.models import RL_Device
from racelink.transport import EV_STATE_CHANGED, EV_STATE_REPORT
from racelink.transport.gateway_serial import GatewaySerialTransport
from racelink.web.dto import serialize_device
from racelink.web.sse import SSEBridge

MAC = "AA:BB:CC:DD:EE:FF"


def host(version):
    return mock.patch.object(release, "VERSION", version)


class ReleaseTests(unittest.TestCase):
    def test_node(self):
        with host("1.2.0.dev7"):
            for byte, expected in {
                0: (None, "unknown"),
                2: (None, "older"),         # what every node before 1.0.0 sends
                31: (None, "older"),
                32: ("1.0", "older"),
                34: ("1.2", "ok"),
                35: ("1.3", "newer"),
                64: ("2.0", "newer"),
            }.items():
                self.assertEqual(release.describe_node(byte), expected, byte)

    def test_gateway(self):
        with host("1.2.0"):
            for version, expected in {
                None: (None, "unknown"),
                (): (None, "older"),        # a report without a version
                (0, 1, 10): (None, "older"),
                (1, 1, 9): ("1.1.9", "older"),
                (1, 2, 5): ("1.2.5", "ok"),  # the third number does not matter
                (1, 3, 0): ("1.3.0", "newer"),
            }.items():
                self.assertEqual(release.describe_gateway(version), expected, version)

    def test_host_and_node_pack_alike(self):
        with host("1.2.3"):
            self.assertEqual(release.host_release(), (1, 2))
            self.assertEqual(release.describe_node(release.pack_release(*release.host_release())), ("1.2", "ok"))

    def test_device_row(self):
        with host("1.0.0"):
            row = serialize_device(RL_Device("A1B2C3000201", 12, "Arch", version=32))
            self.assertEqual((row["version"], row["version_state"]), ("1.0", "ok"))
            row = serialize_device(RL_Device("A1B2C3000201", 12, "Arch", version=2))
            self.assertEqual((row["version"], row["version_state"]), (None, "older"))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.transport = GatewaySerialTransport(port=None)
        self.transport.ident_mac = MAC
        self.states = []
        self.transport.add_listener(lambda ev: self.states.append((ev["state"], ev["state_metadata_ms"])))

    def test_version_from_the_report(self):
        self.assertIsNone(self.transport.gateway_version)
        self.transport._handle_frame(EV_STATE_REPORT, bytes([2, 0xD0, 0x07, 1, 0, 3]))
        self.assertEqual(self.transport.gateway_version, (1, 0, 3))
        # A change of state carries no version and does not touch it.
        self.transport._handle_frame(EV_STATE_CHANGED, bytes([0]))
        self.assertEqual(self.transport.gateway_version, (1, 0, 3))
        self.assertEqual(self.states, [("RX_WINDOW", 2000), ("IDLE", 0)])

    def test_report_of_an_older_gateway(self):
        for body in (bytes([0]), bytes([2, 0xD0, 0x07])):
            self.transport._handle_frame(EV_STATE_REPORT, body)
            self.assertEqual(self.transport.gateway_version, ())


class PageTests(unittest.TestCase):
    """What the page gets with the ``master`` event."""

    def setUp(self):
        self.gateway = types.SimpleNamespace(ident_mac=MAC, gateway_version=None)
        networks = [
            types.SimpleNamespace(id="n1", name="Track", gateway_mac="11:22:33:44:55:66"),
            types.SimpleNamespace(id="n2", name="Start", gateway_mac=MAC.lower()),
        ]
        self.controller = types.SimpleNamespace(
            transports=[self.gateway, types.SimpleNamespace(kind="ethernet", ident_mac="ETH:n3")],
            network_repository=types.SimpleNamespace(
                list=lambda: networks,
                get_by_gateway_mac=lambda mac: next((n for n in networks if n.gateway_mac.upper() == mac), None),
            ),
        )
        self.bridge = SSEBridge()
        self.bridge.masters.attach_controller(self.controller)
        self.sent = []
        self.bridge.masters._broadcast = lambda _topic, payload: self.sent.append(self.releases(payload))
        patch = host("1.0.0")
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def releases(payload):
        return {n["name"]: (n["gateway_version"], n["gateway_version_state"]) for n in payload["networks"]}

    def report(self, version):
        self.gateway.gateway_version = version
        self.bridge.on_transport_event(
            {"type": EV_STATE_REPORT, "state_byte": 0, "state_metadata_ms": 0, "gateway_id": MAC})

    def test_release_stands_at_the_network_of_its_gateway(self):
        self.report((1, 0, 0))
        self.assertEqual(self.sent[-1], {"Track": (None, None), "Start": ("1.0.0", "ok")})

    def test_new_firmware_in_the_same_state_reaches_the_page(self):
        self.report(())
        self.assertEqual(self.sent[-1]["Start"], (None, "older"))
        self.report((1, 0, 0))
        self.assertEqual(self.sent[-1]["Start"], ("1.0.0", "ok"))

    def test_unplugged_gateway_leaves_no_release_behind(self):
        self.report((1, 0, 0))
        self.controller.transports.clear()
        self.assertEqual(self.releases(self.bridge.masters.snapshot())["Start"], (None, None))

    def test_unbound_gateway_does_not_show_up_at_another_network(self):
        self.gateway.ident_mac = "99:99:99:99:99:99"
        self.report((1, 0, 0))
        self.assertEqual(self.sent[-1], {"Track": (None, None), "Start": (None, None)})


if __name__ == "__main__":
    unittest.main()
