"""A test run must not restart or address the devices around this computer, see ``tests/__init__.py``."""

import unittest

import serial

from racelink.transport.ethernet_transport import EthernetTransport


class NoRealDevicesTests(unittest.TestCase):
    def test_no_serial_port_is_opened(self):
        with self.assertRaisesRegex(serial.SerialException, "not opened in a test"):
            serial.Serial("COM5")

    def test_ethernet_stays_on_this_computer(self):
        transport = EthernetTransport("net", host_port=0)
        self.addCleanup(transport.close)
        self.assertTrue(transport.discover_and_open())
        self.assertEqual((transport.bind_host, transport.broadcast_host), ("127.0.0.1", "127.0.0.1"))


if __name__ == "__main__":
    unittest.main()
