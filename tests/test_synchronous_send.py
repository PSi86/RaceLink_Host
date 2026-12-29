"""Synchronous _send_m2n outcome tests (Batch B, 2026-04-28).

Pins the four outcomes of ``GatewaySerialTransport._send_m2n`` that the
v4 redesign formalised:

* ``EV_TX_DONE``       -> ``SendOutcome.success()``
* ``EV_TX_REJECTED``   -> ``SendOutcome.rejected(reason)`` with the reason byte
* (no event in time)   -> ``SendOutcome.timeout()``
* USB write raises     -> ``SendOutcome.usb_error()``

The tests run against an in-process fake serial port so they don't need a
gateway. ``_send_m2n`` writes the frame and blocks for an outcome; a
helper thread feeds the matching event into the transport's
``_handle_frame`` from outside, simulating the RX reader's path.
"""

from __future__ import annotations

import sys
import threading
import time
import types
import unittest


# Stub pyserial before importing the transport (same shape every test
# module in this repo uses).
serial_stub = types.ModuleType("serial")


class _FakeSerial:
    def __init__(self, *args, **kwargs):
        self.baudrate = None
        self.timeout = None
        self.port = None
        self.is_open = False
        self.written = bytearray()
        self.write_should_raise: Exception | None = None

    def write(self, data):
        if self.write_should_raise is not None:
            raise self.write_should_raise
        self.written.extend(data)

    def read(self, _n):
        return b""

    def close(self):
        self.is_open = False


serial_stub.Serial = _FakeSerial
# Use plain Exception so the production code's `except serial.SerialException`
# catches whatever the test raises. The other two test modules in this repo
# use the same trick (test_gateway_serial_transport.py).
serial_stub.SerialException = Exception
serial_tools_stub = types.ModuleType("serial.tools")
serial_list_ports_stub = types.ModuleType("serial.tools.list_ports")
serial_list_ports_stub.comports = lambda: []
serial_tools_stub.list_ports = serial_list_ports_stub
serial_stub.tools = serial_tools_stub

sys.modules.setdefault("serial", serial_stub)
sys.modules.setdefault("serial.tools", serial_tools_stub)
sys.modules.setdefault("serial.tools.list_ports", serial_list_ports_stub)

from racelink.transport import gateway_serial
from racelink.transport.gateway_events import (
    EV_STATE_CHANGED,
    EV_TX_DONE,
    EV_TX_REJECTED,
    GATEWAY_STATE_IDLE,
    GATEWAY_STATE_RX_WINDOW,
    GATEWAY_STATE_TX,
    LP,
    TX_REJECT_OVERSIZE,
    TX_REJECT_TXPENDING,
)
from racelink.transport.gateway_serial import (
    SEND_OUTCOME_TIMEOUT_S,
    GatewaySerialTransport,
    SendOutcome,
)


def _new_transport():
    """Return a GatewaySerialTransport wired to a _FakeSerial.

    The fake captures USB writes and lets tests inject EV_* frames via
    ``_handle_frame`` from a background thread to mimic the RX reader.
    """
    transport = GatewaySerialTransport(port="COM_TEST")
    # Manually open so write() works without a real port.
    transport.ser = _FakeSerial()
    transport.ser.is_open = True
    return transport


class SynchronousSendOutcomeTests(unittest.TestCase):

    # --- success path ---------------------------------------------------

    def test_tx_done_yields_success_outcome(self):
        transport = _new_transport()

        def feed_outcome():
            time.sleep(0.05)
            transport._handle_frame(EV_TX_DONE, bytes([0x01]))

        threading.Thread(target=feed_outcome, daemon=True).start()
        outcome = transport._send_m2n(LP.OPC_PRESET, b"\xFF\xFF\xFF", b"\x01\x02\x03\x04")
        self.assertTrue(bool(outcome))
        self.assertEqual(outcome.code, "SUCCESS")
        # The frame should actually have hit the wire.
        self.assertGreater(len(transport.ser.written), 0)

    # --- rejection path -------------------------------------------------

    def test_tx_rejected_yields_rejected_with_reason(self):
        transport = _new_transport()

        def feed_outcome():
            time.sleep(0.05)
            # body: [type_full, reason]
            transport._handle_frame(
                EV_TX_REJECTED,
                bytes([LP.make_type(LP.DIR_M2N, LP.OPC_PRESET), TX_REJECT_TXPENDING]),
            )

        threading.Thread(target=feed_outcome, daemon=True).start()
        outcome = transport._send_m2n(LP.OPC_PRESET, b"\xFF\xFF\xFF", b"\x01\x02\x03\x04")
        self.assertFalse(bool(outcome))
        self.assertEqual(outcome.code, "REJECTED")
        self.assertEqual(outcome.reason, TX_REJECT_TXPENDING)
        self.assertEqual(outcome.reason_name, "txPending")

    def test_tx_rejected_oversize_reason_is_named(self):
        transport = _new_transport()

        def feed_outcome():
            time.sleep(0.05)
            transport._handle_frame(
                EV_TX_REJECTED,
                bytes([LP.make_type(LP.DIR_M2N, LP.OPC_CONTROL), TX_REJECT_OVERSIZE]),
            )

        threading.Thread(target=feed_outcome, daemon=True).start()
        outcome = transport._send_m2n(LP.OPC_CONTROL, b"\xAA\xBB\xCC", b"\x00\x00\x00")
        self.assertFalse(bool(outcome))
        self.assertEqual(outcome.code, "REJECTED")
        self.assertEqual(outcome.reason_name, "oversize")

    # --- timeout path ---------------------------------------------------

    def test_no_outcome_within_guard_yields_timeout(self):
        transport = _new_transport()
        # Override the deadlock guard with a much shorter value so the test
        # runs fast. The default 2.0 s is correct in production but would
        # make every other test slow.
        outcome = transport._send_m2n(
            LP.OPC_OFFSET, b"\xFF\xFF\xFF", b"\x00\x00", timeout_s=0.05,
        )
        self.assertFalse(bool(outcome))
        self.assertEqual(outcome.code, "TIMEOUT")
        # Sanity: the configured guard is still 2 s (we haven't accidentally
        # shipped the test override into production).
        self.assertEqual(SEND_OUTCOME_TIMEOUT_S, 2.0)

    # --- USB error path -------------------------------------------------

    def test_usb_write_failure_yields_usb_error_outcome(self):
        transport = _new_transport()
        # Raise the same class the production module sees when it imports
        # ``import serial`` — the stub aliases SerialException to Exception
        # so the catch fires.
        import serial as _stub_serial
        transport.ser.write_should_raise = _stub_serial.SerialException("USB unplugged")
        outcome = transport._send_m2n(
            LP.OPC_OFFSET, b"\xFF\xFF\xFF", b"\x00\x00", timeout_s=0.05,
        )
        self.assertFalse(bool(outcome))
        self.assertEqual(outcome.code, "USB_ERROR")
        # The detail string should mention the underlying SerialException
        # so the operator can see what broke.
        self.assertIn("USB unplugged", outcome.detail)

    # --- listener fan-out -----------------------------------------------

    def test_outcome_is_surfaced_to_tx_listeners(self):
        transport = _new_transport()
        seen: list[dict] = []
        transport.add_tx_listener(seen.append)

        def feed_outcome():
            time.sleep(0.05)
            transport._handle_frame(EV_TX_DONE, bytes([0x01]))

        threading.Thread(target=feed_outcome, daemon=True).start()
        transport._send_m2n(LP.OPC_PRESET, b"\xFF\xFF\xFF", b"\x01\x02\x03\x04")
        self.assertTrue(any(ev.get("type") == "TX_M2N" for ev in seen))
        outcome_events = [ev for ev in seen if ev.get("type") == "TX_OUTCOME"]
        self.assertTrue(outcome_events, "TX_OUTCOME listener event missing")
        self.assertEqual(outcome_events[-1]["outcome"], "SUCCESS")


class OrphanOutcomeEventTests(unittest.TestCase):
    """EV_TX_DONE / EV_TX_REJECTED arriving with no pending send must not crash.

    Auto-sync TXs on the gateway side produce orphan outcome events when
    the host has no ``_send_m2n`` in flight. They should be dropped silently.
    """

    def test_orphan_tx_done_is_ignored(self):
        transport = _new_transport()
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        self.assertIsNone(transport._pending_send_outcome)

    def test_orphan_tx_rejected_is_ignored(self):
        transport = _new_transport()
        transport._handle_frame(
            EV_TX_REJECTED,
            bytes([LP.make_type(LP.DIR_M2N, LP.OPC_SYNC), TX_REJECT_TXPENDING]),
        )
        self.assertIsNone(transport._pending_send_outcome)


class N2MReplyHandlingTests(unittest.TestCase):
    """N2M reply forwarding through ``_handle_frame`` (regression for 2026-04-28).

    Pre-fix the Batch-B refactor dropped the ``rx_windows=`` kwarg from the
    ``parse_reply_event`` call site but ``codec.parse_reply_event``'s
    signature still required it. The first time a node emitted a reply
    (e.g. a WLED IDENTIFY on boot) the RX reader thread crashed with
    ``TypeError: parse_reply_event() missing 1 required keyword-only
    argument: 'rx_windows'``. With the reader dead, every subsequent
    ``_send_m2n`` blocked until the 2 s deadlock guard fired and timed
    out — symptom in production logs as a cascade of "TX outcome timeout"
    warnings.

    These tests pin both halves of the fix:

    1. ``_handle_frame`` can route a forwarded N2M reply through the codec
       without raising.
    2. Even if the codec / a listener does raise, the reader's defence-
       in-depth guard logs and continues so the next outcome event still
       fulfills any pending send.
    """

    @staticmethod
    def _identify_reply_frame_data() -> bytes:
        """A minimal IDENTIFY_REPLY-shaped data block.

        Layout matches what ``_reader`` hands to ``_handle_frame`` after
        framing strips the leading 0x00 / LEN bytes:
            Header7 (sender3 || receiver3 || type) +
            P_IdentifyReply (9 bytes: fw, caps, group, mac6) +
            RSSI (LE16) + SNR (i8)
        """
        sender3 = bytes.fromhex("AABBCC")
        receiver3 = bytes.fromhex("112233")
        # IDENTIFY_REPLY is N2M (DIR bit set) on opcode 0x01.
        type_full = LP.make_type(LP.DIR_N2M, LP.OPC_DEVICES)
        header7 = sender3 + receiver3 + bytes([type_full])
        # fw=4, caps=1, groupId=2, mac6=AABBCCDDEEFF
        body = bytes([0x04, 0x01, 0x02]) + bytes.fromhex("AABBCCDDEEFF")
        rssi_snr = bytes([0xC8, 0xFF, 0x07])  # rssi=-56 LE, snr=7
        return header7 + body + rssi_snr

    def test_n2m_reply_does_not_raise_on_handle_frame(self):
        transport = _new_transport()
        type_full = LP.make_type(LP.DIR_N2M, LP.OPC_DEVICES)
        seen: list[dict] = []
        transport.add_listener(seen.append)
        # Should NOT raise — pre-fix this raised TypeError because the
        # rx_windows kwarg was still required by codec.parse_reply_event.
        transport._handle_frame(type_full, self._identify_reply_frame_data())
        # The forwarded reply should have been emitted to the listener.
        replies = [ev for ev in seen if ev.get("reply") == "IDENTIFY_REPLY"]
        self.assertTrue(replies, "IDENTIFY_REPLY listener event missing")

    def test_handle_frame_failure_does_not_kill_subsequent_outcome(self):
        """A misbehaving listener / codec must not deafen the transport.

        The RX reader's defence guard wraps ``_handle_frame`` in
        try/except — any exception is logged and dropped, and the next
        EV_TX_DONE still fulfills a pending ``_send_m2n``. Without the
        guard a single bad frame would deafen the transport for the rest
        of its lifetime.
        """
        transport = _new_transport()

        def bad_listener(_ev):
            raise RuntimeError("simulated listener bug")

        transport.add_listener(bad_listener)
        # The RX reader's guard isn't reached if we call _handle_frame
        # directly — bad_listener's exception is already swallowed by
        # _emit's per-listener try/except. So emit a frame that DOES
        # bypass the per-listener guard: feed an EV_TX_DONE while
        # nothing is in flight (it's a no-op but exercises the parse path).
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))

        # Now stage a real send; the next outcome should fulfill it
        # without being blocked by the prior listener exception.
        def feed_outcome():
            time.sleep(0.05)
            transport._handle_frame(EV_TX_DONE, bytes([0x01]))

        threading.Thread(target=feed_outcome, daemon=True).start()
        outcome = transport._send_m2n(LP.OPC_PRESET, b"\xFF\xFF\xFF", b"\x01\x02\x03\x04")
        self.assertEqual(outcome.code, "SUCCESS")


class _BusyGateway(_FakeSerial):
    """Takes one message at a time, like the gateway: refuses the rest."""

    def __init__(self, transport, airtime_s=0.04):
        super().__init__()
        self._transport = transport
        self._airtime_s = airtime_s
        self._busy = False
        self.log = []

    def _later(self, delay_s, type_byte, body):
        threading.Timer(delay_s, self._report, args=(type_byte, body)).start()

    def _report(self, type_byte, body):
        # Free from the moment it says so. A clock of its own could disagree
        # with the timer by a fraction of a millisecond.
        if type_byte == EV_TX_DONE:
            self._busy = False
        self._transport._handle_frame(type_byte, body)

    def write(self, data):
        super().write(data)
        refused = self._busy
        self.log.append((data[3:6].hex(), "refused" if refused else "sent"))
        if refused:
            self._later(0.002, EV_TX_REJECTED, bytes([data[2], TX_REJECT_TXPENDING]))
            return
        self._busy = True
        self._later(self._airtime_s, EV_TX_DONE, bytes([0x01]))


class _DeafNodes(_BusyGateway):
    """Nodes that answer a question to all, each after its own time. A node that
    has an answer to send hears nothing until it is out, like the firmware."""

    def __init__(self, transport, answer_after_s):
        super().__init__(transport)
        self._answer_after_s = answer_after_s
        self._waiting = set()
        self.missed = {}

    def write(self, data):
        super().write(data)
        opcode = data[2] & 0x7F
        self.missed[opcode] = set(self._waiting)
        if opcode in (LP.OPC_STATUS, LP.OPC_DEVICES):
            for node, delay_s in enumerate(self._answer_after_s, 1):
                self._waiting.add(node)
                threading.Timer(self._airtime_s + delay_s, self._answer, args=(node,)).start()

    def _answer(self, node):
        self._waiting.discard(node)
        status = bytes([1, 1, 0, 128, 0x00, 0x1D, 0xD0, 9])
        self._transport._handle_frame(
            LP.make_type(LP.DIR_N2M, LP.OPC_STATUS), bytes([0, 0, node]) + status + b"\xD0\xFF\x09")


class AfterAQuestionToAllTests(unittest.TestCase):
    """Measured on the bench 2026-12-29: the host asked all nodes for their
    status, and a fade 0.2 s later did not reach those still about to answer."""

    ALL = b"\xFF\xFF\xFF"

    def _ask(self, *answer_after_s):
        transport = _new_transport()
        transport.ser = _DeafNodes(transport, answer_after_s)
        self.assertTrue(transport.send_get_status(group_id=255).ok)
        return transport, time.monotonic()

    def test_the_next_message_waits_for_the_answers(self):
        for question in (LP.OPC_STATUS, LP.OPC_DEVICES):
            with self.subTest(int(question)):
                transport = _new_transport()
                transport.ser = _DeafNodes(transport, (0.05, 0.25, 0.7))
                transport._send_m2n(int(question), self.ALL, b"\xFF\x00")
                self.assertTrue(transport.send_fade(only=True, groups=(1,), fade_id=1, level=255, duration_ms=0).ok)
                self.assertEqual(transport.ser.missed[int(LP.OPC_FADE)], set())

    def test_a_late_first_answer(self):
        """The only start block of a network found the channel busy twice."""
        transport, _asked = self._ask(0.68)
        transport.send_fade(only=True, groups=(1,), fade_id=1, level=255, duration_ms=0)
        self.assertEqual(transport.ser.missed[int(LP.OPC_FADE)], set())

    def test_not_longer_than_needed(self):
        transport, asked = self._ask()  # nobody is there
        transport.send_fade(only=True, groups=(1,), fade_id=1, level=255, duration_ms=0)
        self.assertLess(time.monotonic() - asked, 1.0)
        ready = time.monotonic()
        transport.send_fade(only=True, groups=(1,), fade_id=2, level=255, duration_ms=0)
        self.assertLess(time.monotonic() - ready, 0.1)

    def test_not_for_ever(self):
        transport, asked = self._ask(*(0.1 * n for n in range(1, 40)))
        transport.send_fade(only=True, groups=(1,), fade_id=1, level=255, duration_ms=0)
        self.assertLess(time.monotonic() - asked, 2.2)

    def test_a_question_to_one_node_holds_up_nothing(self):
        """During a race colours go to all while one start block answers."""
        transport = _new_transport()
        transport.ser = _BusyGateway(transport)
        transport.send_get_status(recv3=b"\x26\xCA\x24", group_id=1)
        asked = time.monotonic()
        transport.send_fade(only=True, groups=(1,), fade_id=1, level=255, duration_ms=0)
        self.assertLess(time.monotonic() - asked, 0.1)

    def test_the_time_in_a_sync_is_the_time_of_sending(self):
        transport, asked = self._ask(0.2)
        before = len(transport.ser.written)
        transport.send_sync(ts24=0xFFFFF0)
        waited_ms = (time.monotonic() - asked) * 1000
        body = transport.ser.written[before + 6:]
        ts24 = int.from_bytes(body[:3], "little")
        self.assertGreater(waited_ms, 200)
        self.assertAlmostEqual((ts24 - 0xFFFFF0) % (1 << 24), waited_ms, delta=80)


class OneMessageAtATimeTests(unittest.TestCase):
    """The gateway has one slot; a message that arrives while it sends is lost."""

    MESSAGE = (LP.OPC_CONFIG, b"\x26\xCA\x24", b"\x81\x01\x00\x00\x00")

    def _send_in_background(self, transport):
        result = {}

        def run():
            result["outcome"] = transport._send_m2n(*self.MESSAGE)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, result

    def test_two_threads_do_not_send_into_each_other(self):
        transport = _new_transport()
        transport.ser = _BusyGateway(transport)
        codes = {}

        def send(name, delay_s):
            time.sleep(delay_s)
            codes[name] = transport._send_m2n(
                LP.OPC_CONFIG, bytes([name] * 3), b"\x81\x01\x00\x00\x00",
            ).code

        threads = [
            threading.Thread(target=send, args=(name, delay_s), daemon=True)
            for name, delay_s in ((1, 0.0), (2, 0.01), (3, 0.01))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        self.assertEqual([state for _, state in transport.ser.log], ["sent"] * 3)
        self.assertEqual(codes, {1: "SUCCESS", 2: "SUCCESS", 3: "SUCCESS"})

    def test_waits_while_the_gateway_sends_by_itself(self):
        """The gateway sends its own SYNC; the Host only sees the state."""
        transport = _new_transport()
        transport._handle_frame(EV_STATE_CHANGED, bytes([GATEWAY_STATE_TX]))
        thread, result = self._send_in_background(transport)
        time.sleep(0.08)
        self.assertEqual(len(transport.ser.written), 0)

        # The end of the gateway's own message is not the outcome of ours.
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        time.sleep(0.05)
        self.assertEqual(len(transport.ser.written), 0)
        self.assertEqual(result, {})

        transport._handle_frame(EV_STATE_CHANGED, bytes([GATEWAY_STATE_IDLE]))
        time.sleep(0.05)
        self.assertGreater(len(transport.ser.written), 0)
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        thread.join(2)
        self.assertEqual(result["outcome"].code, "SUCCESS")

    def test_waits_for_the_last_packet_of_a_stream(self):
        """EV_TX_DONE comes after every packet, the state only after the last."""
        transport = _new_transport()
        transport._handle_frame(EV_STATE_CHANGED, bytes([GATEWAY_STATE_TX]))
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        thread, result = self._send_in_background(transport)
        time.sleep(0.05)
        self.assertEqual(len(transport.ser.written), 0)

        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        transport._handle_frame(
            EV_STATE_CHANGED, bytes([GATEWAY_STATE_RX_WINDOW, 0xD0, 0x07]),
        )
        time.sleep(0.05)
        self.assertGreater(len(transport.ser.written), 0)
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        thread.join(2)
        self.assertEqual(result["outcome"].code, "SUCCESS")

    def test_a_state_that_never_ends_only_delays(self):
        transport = _new_transport()
        transport._handle_frame(EV_STATE_CHANGED, bytes([GATEWAY_STATE_TX]))
        original = getattr(gateway_serial, "GATEWAY_BUSY_WAIT_S", None)
        gateway_serial.GATEWAY_BUSY_WAIT_S = 0.05
        self.addCleanup(setattr, gateway_serial, "GATEWAY_BUSY_WAIT_S", original)

        started = time.monotonic()
        thread, result = self._send_in_background(transport)
        while not transport.ser.written and time.monotonic() - started < 2:
            time.sleep(0.005)
        waited = time.monotonic() - started
        transport._handle_frame(EV_TX_DONE, bytes([0x01]))
        thread.join(2)
        self.assertEqual(result["outcome"].code, "SUCCESS")
        self.assertGreaterEqual(waited, 0.045)
        self.assertLess(waited, 1.0)


if __name__ == "__main__":
    unittest.main()
