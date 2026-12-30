"""The host searches its gateways without disturbing whoever uses a USB port already.

RotorHazard receivers sit on USB ports beside the gateways. An ESP32-C5 even has
the same USB identification as some of our gateways, so only its use tells them
apart.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import unittest
from unittest import mock

import tests.test_gateway_serial_transport  # noqa: F401  (stands in for a missing pyserial)
from racelink import controller as controller_module
from racelink.controller import GW_ERR_PORT_BUSY, classify_gateway_error
from racelink.transport import gateway_serial, port_usage
from racelink.transport.gateway_serial import GatewaySerialTransport

RECEIVER = "/dev/ttyACM1"
GATEWAY = "/dev/ttyUSB0"
MAC = "9C:13:9E:9E:1C:10"
OTHER = 4711


class _Port:
    description = "USB JTAG/serial debug unit"
    vid = 0x303A
    pid = 0x1001

    def __init__(self, device):
        self.device = device


class _Serial:
    """Every port answers as a gateway, so a wrong search cannot go unnoticed."""

    opened: list = []

    def __init__(self, *_args, **_kwargs):
        self.port = None
        self.is_open = False

    def open(self):
        self.is_open = True
        self.opened.append(self.port)

    def close(self):
        self.is_open = False

    def reset_input_buffer(self):
        pass

    def write(self, _data):
        pass

    def read(self, _size):
        return b"RaceLink_Gateway_v4" + MAC.encode()


class PortUsageTests(unittest.TestCase):

    def setUp(self):
        self.files = {os.getpid(): [], OTHER: []}
        _Serial.opened = []
        port_usage._left_alone.clear()
        self.addCleanup(port_usage._left_alone.clear)
        for patch in (
            mock.patch.object(port_usage, "_processes", lambda: list(self.files)),
            mock.patch.object(port_usage, "_open_files", lambda pid: iter(self.files[pid])),
            mock.patch.object(port_usage.os.path, "realpath", lambda path: path),
            mock.patch.object(gateway_serial.serial, "Serial", _Serial),
            mock.patch.object(gateway_serial.time, "sleep", lambda _s: None),
            mock.patch.object(
                gateway_serial.serial.tools.list_ports, "comports",
                lambda: [_Port(RECEIVER), _Port(GATEWAY)],
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_receiver_of_rotorhazard_is_not_touched(self):
        # As a plugin the host runs in the same process as RotorHazard.
        self.files[os.getpid()] = ["/dev/null", RECEIVER]
        self.assertEqual(GatewaySerialTransport.enumerate_all(), [(GATEWAY, MAC)])
        self.assertEqual(_Serial.opened, [GATEWAY])

    def test_receiver_of_a_second_server_is_not_touched(self):
        self.files[OTHER] = [RECEIVER]
        self.assertEqual(GatewaySerialTransport.enumerate_all(), [(GATEWAY, MAC)])
        self.assertEqual(_Serial.opened, [GATEWAY])

    def test_free_ports_are_searched_as_before(self):
        self.assertEqual(
            GatewaySerialTransport.enumerate_all(), [(RECEIVER, MAC), (GATEWAY, MAC)],
        )

    def test_port_is_searched_again_when_it_is_free(self):
        self.files[OTHER] = [RECEIVER]
        GatewaySerialTransport.enumerate_all()
        self.assertEqual(port_usage.ports_left_alone(), [RECEIVER])
        self.files[OTHER] = []
        self.assertIn((RECEIVER, MAC), GatewaySerialTransport.enumerate_all())
        self.assertEqual(port_usage.ports_left_alone(), [])

    def test_unplugged_port_is_forgotten(self):
        self.files[OTHER] = [RECEIVER]
        GatewaySerialTransport.enumerate_all()
        with mock.patch.object(
            gateway_serial.serial.tools.list_ports, "comports", lambda: [_Port(GATEWAY)],
        ):
            GatewaySerialTransport.enumerate_all()
        self.assertEqual(port_usage.ports_left_alone(), [])

    def test_repeated_search_says_it_once(self):
        # A missing gateway is searched every five seconds.
        self.files[OTHER] = [RECEIVER]
        with self.assertLogs("racelink_transport", level="INFO") as log:
            for _ in range(3):
                GatewaySerialTransport.enumerate_all()
        self.assertEqual(len([line for line in log.output if RECEIVER in line]), 1)

    def test_walk_for_the_first_gateway_skips_it_too(self):
        self.files[OTHER] = [RECEIVER]
        transport = GatewaySerialTransport()
        self.assertTrue(transport.discover_and_open())
        self.assertEqual(transport.port, GATEWAY)
        self.assertEqual(_Serial.opened, [GATEWAY])
        self.assertTrue(transport.last_discovery_had_busy_port)

    def test_chosen_port_with_a_receiver_is_refused(self):
        self.files[os.getpid()] = [RECEIVER]
        transport = GatewaySerialTransport(port=RECEIVER)
        with self.assertRaises(gateway_serial.serial.SerialException) as caught:
            transport.discover_and_open()
        self.assertEqual(_Serial.opened, [])
        self.assertEqual(classify_gateway_error(str(caught.exception)), GW_ERR_PORT_BUSY)

    def test_missing_gateway_names_the_ports_left_out(self):
        from tests.test_transport_init_enumerate_all import _make_controller

        self.files[OTHER] = [RECEIVER, GATEWAY]
        host = _make_controller()
        with mock.patch.object(controller_module.threading, "Timer"):
            host.discoverPort({}, origin="auto")
        self.assertFalse(host.ready)
        self.assertEqual(host.last_gateway_error["code"], "NOT_FOUND")
        self.assertIn(RECEIVER, host.last_gateway_error["reason"])
        self.assertIn(GATEWAY, host.last_gateway_error["reason"])


class NoProcessListTests(unittest.TestCase):

    def test_system_without_proc_finds_no_holder(self):
        with mock.patch.object(port_usage, "_PROC", "/does/not/exist"):
            self.assertIsNone(port_usage.port_holder(GATEWAY))


@unittest.skipUnless(sys.platform == "linux", "needs /proc and pseudo terminals")
class RealPortTests(unittest.TestCase):
    """The same with a real open device, in a program of its own."""

    def _bytes_written_with_port_open_in(self, holder: str) -> str:
        script = textwrap.dedent("""
            import os, pty, subprocess, sys, threading, time, tty
            from types import SimpleNamespace
            import serial.tools.list_ports as list_ports
            from racelink.transport.gateway_serial import GatewaySerialTransport
            master, slave = pty.openpty()
            tty.setraw(slave)
            name = os.ttyname(slave)
            child = None
            if sys.argv[1] != "this":
                os.close(slave)
            if sys.argv[1] == "another":
                child = subprocess.Popen(
                    [sys.executable, "-c",
                     "import os,sys; os.open(sys.argv[1], os.O_RDWR); print(1, flush=True); sys.stdin.read()",
                     name], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                child.stdout.readline()
            seen = bytearray()
            def read():
                while True:
                    try:
                        seen.extend(os.read(master, 100))
                    except OSError:
                        time.sleep(.01)
            threading.Thread(target=read, daemon=True).start()
            list_ports.comports = lambda: [SimpleNamespace(device=name, description="USB")]
            GatewaySerialTransport.enumerate_all()
            time.sleep(.1)
            if child:
                child.kill()
            print(seen.hex())
        """)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        done = subprocess.run(
            [sys.executable, "-c", script, holder], capture_output=True, text=True,
            timeout=30, env={**os.environ, "PYTHONPATH": root},
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_nothing_is_written_into_a_port_of_this_process(self):
        self.assertEqual(self._bytes_written_with_port_open_in("this"), "")

    def test_nothing_is_written_into_a_port_of_another_process(self):
        self.assertEqual(self._bytes_written_with_port_open_in("another"), "")

    def test_a_free_port_is_asked(self):
        self.assertEqual(self._bytes_written_with_port_open_in("nobody"), "000101ff")


if __name__ == "__main__":
    unittest.main()
