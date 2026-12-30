"""Whether a device is dimmed: only the device itself can say so.

A fade, a colour and the SYNC for an armed colour have no answer. The host asks
afterwards, but not while the radio is needed.
"""

from __future__ import annotations

import threading
import types
import unittest
from unittest import mock

from racelink.domain import RL_Device
from racelink.domain.flags import RL_FLAG_DIMMED
from racelink.services import dimming_watch
from racelink.services.dimming_watch import DimmingWatch
from racelink.transport import LP
from racelink.transport.broadcast_target import BroadcastTarget
from racelink.web.tasks import TaskManager

from . import test_group_restore as radio_tests
from .test_group_restore import GW_A, NODE_1, NODE_2, wait_for

COLOUR = {"mode": 1, "brightness": 90}


class DimmingRadio(radio_tests.Radio):
    """Nodes that are dimmed by a fade and brought back by a colour, like the
    firmware. ``deaf``: they miss everything but the question for the status."""

    def __init__(self, ident, nodes):
        super().__init__(ident, nodes)
        self.level = dict.fromkeys(nodes, 255)
        self.armed = set()
        self.deaf = False
        self.asked = 0

    def _went_out(self, opcode):
        for cb in list(self._tx_listeners):
            cb({"type": "TX_M2N", "opc": int(opcode), "recv3": b"\xFF\xFF\xFF", "gateway_id": self.ident_mac})
        return self._ok()

    def send_fade(self, *, only, groups, fade_id, level, duration_ms):
        for mac, group in self.nodes.items():
            if (group in groups) == only and not self.deaf:
                self.level[mac] = level
        return self._went_out(LP.OPC_FADE)

    def send_control(self, *, recv3, group_id, flags, **_fields):
        for mac, group in self.nodes.items():
            if group_id in (group, 255) and not self.deaf and not flags & 0x40:
                if flags & 0x02:
                    self.armed.add(mac)
                else:
                    self.level[mac] = 255
        return self._went_out(LP.OPC_CONTROL)

    def send_sync(self, *, recv3, ts24, brightness, flags=0):
        if flags and not self.deaf:
            self.level.update(dict.fromkeys(self.armed, 255))
            self.armed.clear()
        return self._went_out(LP.OPC_SYNC)

    def send_get_status(self, recv3=b"\xFF\xFF\xFF", group_id=255, flags=0):
        self.asked += 1
        for mac in self.nodes:
            self._later({
                "opc": LP.OPC_STATUS, "reply": "STATUS_REPLY", "sender3": bytes.fromhex(mac)[-3:],
                "flags": 1 | (RL_FLAG_DIMMED if self.level[mac] < 255 else 0), "configByte": 0,
                "effectId": 0, "brightness": 90, "vbat_mV": 7400,
                "node_rssi": -40, "node_snr": 9, "host_rssi": -40, "host_snr": 9,
            })
        return self._went_out(LP.OPC_STATUS)


class WithARealHost(radio_tests.HostWithRadio):
    def setUp(self):
        super().setUp()
        for name, value in (("SETTLE_S", 0.02), ("QUIET_S", 0.02), ("POLL_S", 0.01)):
            patch = mock.patch.object(dimming_watch, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.dev, self.other = self.known(NODE_1, 1), self.known(NODE_2, 2)
        self.radio = DimmingRadio(GW_A, {NODE_1: 1, NODE_2: 2})
        self.start_host(self.radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.told = []
        self.host.dimming_watch.attach_page(lambda: True, lambda *a: self.told.append(a))
        self.radio.asked = 0

    def fade(self, percent, *groups):
        self.assertTrue(self.host.fade_service.send_fade(
            only=True, groups=groups, level=255 * percent // 100, duration_ms=0).ok)

    def sync(self):
        self.host.sync_service.send_sync(1, 0, trigger_armed=True, target=BroadcastTarget.all_attached(self.host))

    def settled(self, *expected):
        self.assertTrue(wait_for(lambda: (self.dev.dimmed, self.other.dimmed) == expected),
                        (self.dev.dimmed, self.other.dimmed))

    def test_after_a_fade_down_and_up(self):
        """Measured on the bench: nothing was shown after the first, and
        "dimmed" still after the second."""
        self.fade(50, 1)
        self.assertIsNone(self.dev.dimmed)
        self.assertIs(self.other.dimmed, False)
        self.settled(True, False)
        refresh = ("refresh", {"what": ["devices"]})
        self.assertTrue(wait_for(lambda: self.told == [refresh, refresh]), self.told)
        self.fade(100, 1)
        self.assertIsNone(self.dev.dimmed)
        self.settled(False, False)

    def test_the_page_knows_during_a_race_that_it_is_unknown(self):
        """It showed the state from before the fade until the first answer."""
        self.host.dimming_watch.on_sent({"opc": int(LP.OPC_SEAT_COLORS), "gateway_id": GW_A})
        self.fade(50, 1, 2)
        self.assertTrue(wait_for(lambda: self.told, 1))
        self.assertEqual((self.dev.dimmed, self.other.dimmed, self.radio.asked), (None, None, 0))
        self.fade(60, 1, 2)
        self.assertFalse(wait_for(lambda: len(self.told) > 1, 0.1), "nothing new")

    def test_a_fade_the_node_has_missed(self):
        self.radio.deaf = True
        self.fade(50, 1)
        self.assertTrue(wait_for(lambda: self.radio.asked))
        self.settled(False, False)

    def test_an_armed_colour_ends_it_with_the_sync(self):
        self.fade(50, 1, 2)
        self.settled(True, True)
        self.host.control_service.send_control(targetGroup=1, params={**COLOUR, "arm_on_sync": True})
        self.host.control_service.send_control(targetGroup=2, params={**COLOUR, "arm_on_sync": True, "keep_dimming": True})
        self.assertEqual((self.dev.dimmed, self.other.dimmed), (True, True))
        self.sync()
        self.assertEqual((self.dev.dimmed, self.other.dimmed), (None, True))
        self.settled(False, True)

    def test_a_colour_ends_it_at_once(self):
        self.fade(50, 1)
        self.settled(True, False)
        self.host.control_service.send_control(targetGroup=1, params=COLOUR)
        self.settled(False, False)

    def test_a_colour_for_all_groups_ends_it(self):
        """They stayed "dimmed" in the list, the message was noted on no device."""
        self.fade(50, 1, 2)
        self.settled(True, True)
        self.host.control_service.send_control(targetGroup=255, params=COLOUR)
        self.assertEqual((self.dev.dimmed, self.other.dimmed), (None, None))
        self.settled(False, False)

    def test_colours_without_a_fade_ask_nothing(self):
        self.host.control_service.send_control(targetGroup=1, params=COLOUR)
        self.host.control_service.send_control(targetGroup=1, params={**COLOUR, "arm_on_sync": True})
        self.sync()
        self.fade(100, 1)
        self.assertEqual((self.dev.dimmed, self.host.dimming_watch._due), (False, {}))


class BesideATaskTests(radio_tests.HostWithRadio):
    """Seen on the bench: a search round got no answer at all, because the nodes
    were answering the question of the watch, sent just before."""

    def setUp(self):
        super().setUp()
        self.known(NODE_1, 1), self.known(NODE_2, 2)
        self.radio = DimmingRadio(GW_A, {NODE_1: 1})  # the other one is off
        self.start_host(self.radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.radio.asked = 0
        self.status = self.host.status_service
        self.tasks = TaskManager(
            broadcaster=lambda *_a: None, master_state=mock.MagicMock(), wait_for_radio=self.status.wait_for_refresh)
        self.host.attach_task_manager(self.tasks)
        self.open_when_it_began = []

    def begin(self):
        self.tasks.start("discover", lambda: self.open_when_it_began.append(
            len(self.host.gateway_service._registry_for(GW_A)._broadcast)))

    def test_asks_twice_without_a_task(self):
        self.assertTrue(self.status.refresh_network(self.radio))
        self.assertEqual(self.radio.asked, 2)

    def test_the_task_waits_for_the_question_and_no_other_follows(self):
        send = self.radio.send_get_status
        self.radio.send_get_status = lambda **kw: (self.begin(), send(**kw))[1]
        self.assertFalse(self.status.refresh_network(self.radio))
        self.assertTrue(wait_for(lambda: self.open_when_it_began))
        self.assertEqual((self.radio.asked, self.open_when_it_began), (1, [0]))

    def test_a_further_question_gives_way(self):
        """On the bench the second one followed a fade by 0.2 s, and the start
        block answering it missed the next fade."""
        self.assertFalse(self.status.refresh_network(self.radio, go_on=lambda: False))
        self.assertEqual(self.radio.asked, 1)

    def test_no_question_beside_a_running_task(self):
        go_on = threading.Event()
        self.tasks.start("discover", lambda: go_on.wait(5))
        self.assertFalse(self.status.refresh_network(self.radio))
        go_on.set()
        self.assertEqual(self.radio.asked, 0)


class WhenItAsksTests(unittest.TestCase):
    """The clock is set by hand."""

    def setUp(self):
        self.now = 1000.0
        self.dev = RL_Device(addr=NODE_1, dev_type=4, name="n", groupId=1)
        self.transport = types.SimpleNamespace(ident_mac=GW_A)
        self.busy = {"task": False, "scene": False, "race": False}
        self.controller = types.SimpleNamespace(
            transports=[self.transport], transport_for_device=lambda _mac: self.transport,
            device_repository=types.SimpleNamespace(list=lambda: [self.dev]),
            is_task_running=lambda: self.busy["task"], race_active=lambda: self.busy["race"],
            group_change_gate=types.SimpleNamespace(is_busy=lambda: self.busy["scene"]),
        )
        self.asked = []
        self.watch = DimmingWatch(
            self.controller, types.SimpleNamespace(refresh_network=self.refresh),
            clock=lambda: self.now,
        )
        self.watch._thread = object()  # the test asks itself
        self.page = True
        self.watch.attach_page(lambda: self.page, lambda *_a: None)

    def refresh(self, _transport, go_on):
        self.asked.append(self.now)
        self.go_on = go_on
        return not self.busy["task"]

    def sent(self, opcode):
        self.watch.on_sent({"opc": int(opcode), "gateway_id": GW_A})

    def fade(self, duration_ms=0):
        self.sent(LP.OPC_FADE)
        self.watch.fade_sent(self.transport, [(True, (1,))], 100, duration_ms)

    def at(self, seconds):
        """Whether it asks at this moment."""
        self.now = 1000.0 + seconds
        before = len(self.asked)
        self.watch.ask_if_free()
        return len(self.asked) > before

    def test_when_the_fade_is_over(self):
        self.fade(duration_ms=5000)
        self.assertEqual([self.at(5.9), self.at(6.1), self.at(9)], [False, True, False])

    def test_not_right_after_another_message(self):
        self.fade()
        self.now += 1.5
        self.sent(LP.OPC_CONTROL)
        self.assertEqual([self.at(3.4), self.at(3.6)], [False, True])

    def test_a_message_between_two_questions(self):
        self.fade()
        self.assertTrue(self.at(5))
        self.assertTrue(self.go_on())
        self.sent(LP.OPC_FADE)
        self.assertFalse(self.go_on())

    def test_not_during_a_race(self):
        for opcode in (LP.OPC_SEAT_COLORS, LP.OPC_TRACK_FX, LP.OPC_STREAM):
            with self.subTest(opcode=int(opcode)):
                self.now = 1000.0
                self.sent(opcode)
                self.fade()
                self.assertEqual([self.at(30), self.at(59), self.at(61)], [False, False, True])

    def test_not_while_a_scene_or_a_task_runs(self):
        for what in self.busy:
            with self.subTest(what):
                self.now = 1000.0
                self.fade()
                self.busy[what] = True
                self.assertFalse(self.at(10))
                self.busy[what] = False
                self.assertTrue(self.at(11))

    def test_again_after_a_task_that_came_in_between(self):
        self.fade()
        with mock.patch.object(self.watch, "_free", return_value=True):
            self.busy["task"] = True  # starts right after the look at the clock
            self.assertTrue(self.at(5))
        self.assertFalse(self.at(6))
        self.busy["task"] = False
        self.assertEqual([self.at(7), self.at(12)], [True, False])

    def test_only_when_somebody_looks(self):
        self.page = False
        self.fade()
        self.assertFalse(self.at(10))
        self.page = True
        self.assertTrue(self.at(11))

    def test_an_armed_colour_with_an_offset(self):
        self.dev.dimmed = True
        self.watch.offset_sent(self.dev, "linear", {"base_ms": 1000, "step_ms": 3000})
        self.watch.colour_sent(self.dev, 0x02 | 0x20)
        self.watch.sync_sent(self.transport)
        self.assertEqual([self.at(4.9), self.at(5.1)], [False, True])

    def test_not_while_a_colour_waits_for_its_sync(self):
        """The SYNC may start a race, and the answers would hold it up."""
        self.fade()
        self.watch.colour_sent(self.dev, 0x02)
        self.assertFalse(self.at(10))
        self.watch.sync_sent(self.transport)
        self.assertTrue(self.at(12))

    def test_a_sync_that_never_comes(self):
        self.fade()
        self.watch.colour_sent(self.dev, 0x02)
        self.assertEqual([self.at(59), self.at(61)], [False, True])

    def test_the_last_armed_colour_counts(self):
        self.dev.dimmed = True
        self.watch.colour_sent(self.dev, 0x02)
        self.watch.colour_sent(self.dev, 0x02 | 0x40)
        self.watch.sync_sent(self.transport)
        self.assertIs(self.dev.dimmed, True)


if __name__ == "__main__":
    unittest.main()
