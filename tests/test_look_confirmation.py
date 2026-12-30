"""Effect, brightness and flags of a device: sent is not confirmed.

No colour and no preset has an answer. The device list shows the values that
were sent, and marks them until the node reports its status.
"""

from __future__ import annotations

import time
import unittest
from unittest import mock

from racelink.domain import RL_Device
from racelink.services import dimming_watch
from racelink.transport import LP
from racelink.transport.broadcast_target import BroadcastTarget
from racelink.transport.gateway_serial import SendOutcome
from racelink.web.dto import serialize_device

from . import test_group_restore as radio_tests
from .test_group_restore import GW_A, NODE_1, NODE_2, wait_for

ALL = ["flags", "effectId", "brightness"]
ARM, OFFSET = 0x02, 0x20


class LookRadio(radio_tests.Radio):
    """Nodes that show what they are told, like the firmware: an armed colour
    waits for the SYNC, one without the bit cancels it, a preset does not.
    ``deaf``: they miss everything but the question for the status."""

    def __init__(self, ident, nodes):
        super().__init__(ident, nodes)
        self.look = {mac: {"flags": 5, "effectId": 0, "brightness": 128} for mac in nodes}
        self.armed = {}
        self.deaf = self.refuses = False
        self.asked = 0

    def _went_out(self, opcode):
        for cb in list(self._tx_listeners):
            cb({"type": "TX_M2N", "opc": int(opcode), "recv3": b"\xFF\xFF\xFF", "gateway_id": self.ident_mac})
        return self._ok()

    def _hearing(self, recv3, group_id):
        return [mac for mac, group in self.nodes.items() if not self.deaf and group_id in (255, group)
                and bytes(recv3) in (b"\xFF\xFF\xFF", bytes.fromhex(mac)[-3:])]

    def send_control(self, *, recv3, group_id, flags, mode=None, brightness=None, **_fields):
        if self.refuses:
            return SendOutcome.rejected(LP.TX_REJECT_OVERSIZE)
        new = {k: v for k, v in (("effectId", mode), ("brightness", brightness)) if v is not None}
        for mac in self._hearing(recv3, group_id):
            self.look[mac]["flags"] = flags
            if flags & ARM:
                self.armed[mac] = new
            else:
                self.armed.pop(mac, None)
                self.look[mac].update(new)
        return self._went_out(LP.OPC_CONTROL)

    def send_preset(self, recv3, group_id, flags, preset_id, brightness):
        for mac in self._hearing(recv3, group_id):
            self.look[mac].update(effectId=40 + preset_id, brightness=brightness)
        return self._went_out(LP.OPC_PRESET)

    def send_sync(self, *, recv3, ts24, brightness, flags=0):
        if flags and not self.deaf:
            for mac, new in self.armed.items():
                self.look[mac].update(new)
            self.armed.clear()
        return self._went_out(LP.OPC_SYNC)

    def send_get_status(self, recv3=b"\xFF\xFF\xFF", group_id=255, flags=0):
        self.asked += 1
        return self._went_out(LP.OPC_STATUS)

    def report(self, mac):
        self._emit({
            "opc": LP.OPC_STATUS, "reply": "STATUS_REPLY", "sender3": bytes.fromhex(mac)[-3:],
            "configByte": 0, "vbat_mV": 7400, "node_rssi": -40, "node_snr": 9, "host_rssi": -40,
            "host_snr": 9, "gateway_id": self.ident_mac, **self.look[mac],
        })


class WithARealHost(radio_tests.HostWithRadio):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(dimming_watch, "POLL_S", 0.01)
        patch.start()
        self.addCleanup(patch.stop)
        self.dev, self.other = self.known(NODE_1, 1), self.known(NODE_2, 2)
        self.radio = LookRadio(GW_A, {NODE_1: 1, NODE_2: 2})
        self.start_host(self.radio)
        self.assertTrue(self.host.group_restore_service.join())
        self.told = []
        self.host.dimming_watch.attach_page(lambda: True, lambda *a: self.told.append(a))
        self.report()
        self.radio.asked = 0
        self.assertEqual((self.dev.unconfirmed, self.other.unconfirmed), ([], []))

    def report(self):
        self.radio.report(NODE_1)
        self.radio.report(NODE_2)

    def effect(self, mode=9, brightness=90, group=1, **more):
        return self.host.control_service.send_control(
            targetGroup=group, params={"mode": mode, "brightness": brightness, **more})

    def sync(self):
        self.host.sync_service.send_sync(1, 0, trigger_armed=True, target=BroadcastTarget.all_attached(self.host))

    def shown(self, dev=None):
        dev = dev or self.dev
        return dev.effectId, dev.brightness, sorted(set(dev.unconfirmed) - {"flags"})

    def test_an_effect_counts_when_the_node_says_so(self):
        self.effect(9, 90)
        self.assertEqual(self.shown(), (9, 90, ["brightness", "effectId"]))
        self.assertEqual(self.shown(self.other), (0, 128, []))
        self.report()
        self.assertEqual(self.shown(), (9, 90, []))

    def test_a_node_that_has_missed_it(self):
        """Seen on the bench: 65 and then 61 were shown for a start block that
        had heard neither and still had 63."""
        self.radio.deaf = True
        self.effect(9, 65)
        self.effect(9, 61)
        self.assertEqual(self.shown(), (9, 61, ["brightness", "effectId"]))
        self.report()
        self.assertEqual(self.shown(), (0, 128, []))

    def test_the_page_learns_it_and_the_radio_stays_quiet(self):
        refresh = ("refresh", {"what": ["devices"]})
        self.effect(9, 90)
        self.assertTrue(wait_for(lambda: self.told == [refresh]), self.told)
        self.effect(9, 90)
        self.assertFalse(wait_for(lambda: len(self.told) > 1, 0.1), "nothing new")
        self.effect(9, 91)
        self.assertTrue(wait_for(lambda: self.told == [refresh, refresh]), self.told)
        self.assertEqual(self.radio.asked, 0)

    def test_what_the_message_does_not_carry_stays_confirmed(self):
        self.host.control_service.send_control(targetGroup=1, params={"brightness": 90})
        self.assertEqual(self.shown(), (0, 90, ["brightness"]))

    def test_what_is_the_same_either_way_stays_confirmed(self):
        self.effect(9, 128)
        self.assertEqual(self.shown(), (9, 128, ["effectId"]))

    def test_one_device(self):
        self.host.control_service.send_control(targetDevice=self.dev, params={"mode": 9})
        self.assertEqual(self.shown(), (9, 128, ["effectId"]))
        self.assertEqual(self.shown(self.other), (0, 128, []))

    def test_all_groups(self):
        """An effect for all groups changed nothing in the list."""
        self.effect(9, 90, group=255)
        for dev in (self.dev, self.other):
            self.assertEqual(self.shown(dev), (9, 90, ["brightness", "effectId"]))

    def test_a_message_the_gateway_has_refused(self):
        self.radio.refuses = True
        self.assertFalse(self.effect(9, 90))
        self.assertEqual(self.shown(), (0, 128, []))

    def test_an_armed_effect_is_shown_after_the_sync(self):
        """It was shown at once, and after a status not even then."""
        self.effect(9, 90, arm_on_sync=True)
        self.assertEqual(self.shown(), (0, 128, []))
        self.report()
        self.sync()
        self.assertEqual(self.shown(), (9, 90, ["brightness", "effectId"]))
        self.assertEqual(self.shown(self.other), (0, 128, []))
        self.report()
        self.sync()
        self.assertEqual(self.shown(), (9, 90, []))

    def test_an_armed_effect_that_a_colour_has_cancelled(self):
        self.effect(9, 90, arm_on_sync=True)
        self.effect(5, 50)
        self.sync()
        self.assertEqual(self.shown(), (5, 50, ["brightness", "effectId"]))
        self.report()
        self.assertEqual(self.shown(), (5, 50, []))

    def test_an_armed_effect_the_node_has_missed(self):
        self.radio.deaf = True
        self.effect(9, 90, arm_on_sync=True)
        self.report()  # without the bit "armed"
        self.sync()
        self.assertEqual(self.shown(), (0, 128, []))

    def test_an_armed_effect_with_an_offset(self):
        """The node applies it that much later, and reports the old one until then."""
        self.host.control_service.send_offset(targetGroup=1, mode="linear", base_ms=200, step_ms=0)
        self.effect(9, 90, arm_on_sync=True, offset_mode=True)
        before = dict(self.radio.look[NODE_1])
        self.sync()
        after, self.radio.look[NODE_1] = self.radio.look[NODE_1], before
        self.report()
        self.assertEqual(self.shown(), (0, 128, ["brightness", "effectId"]))
        self.radio.look[NODE_1] = after
        time.sleep(0.5)
        self.report()
        self.assertEqual(self.shown(), (9, 90, []))

    def test_a_wled_preset(self):
        """The host does not know which effect it brings."""
        self.host.control_service.send_wled_preset(targetGroup=1, params={"presetId": 3, "brightness": 70})
        self.assertEqual(self.shown(), (0, 70, ["brightness", "effectId"]))
        self.host.control_service.send_wled_preset(targetDevice=self.other, params={"presetId": 3, "brightness": 70})
        self.assertEqual(self.shown(self.other), (0, 70, ["brightness", "effectId"]))
        self.report()
        self.assertEqual(self.shown(), (43, 70, []))

    def test_a_wled_preset_leaves_an_armed_effect(self):
        self.effect(9, 90, arm_on_sync=True)
        self.host.control_service.send_wled_preset(targetGroup=1, params={"presetId": 3, "brightness": 70})
        self.sync()
        self.assertEqual(self.shown(), (9, 90, ["brightness", "effectId"]))

    def test_a_node_that_was_restarted(self):
        """It announces itself without a group and shows its start colour."""
        self.effect(9, 90, arm_on_sync=True)
        self.radio.nodes[NODE_1] = 0
        self.radio.announce(NODE_1)
        self.assertEqual(self.shown(), (0, 128, ["brightness", "effectId"]))
        self.sync()
        self.assertEqual(self.shown(), (0, 128, ["brightness", "effectId"]))
        self.radio.announce(NODE_2)  # only answers a search
        self.assertEqual(self.shown(self.other), (0, 128, []))

    def test_the_flags_as_well(self):
        self.effect(9, 0)
        self.assertEqual((self.dev.flags & 1, "flags" in self.dev.unconfirmed), (0, True))
        self.report()
        self.assertNotIn("flags", self.dev.unconfirmed)

    def test_what_the_page_gets(self):
        self.assertEqual(serialize_device(self.dev)["unconfirmed"], [])
        self.effect(9, 90)
        self.assertEqual(serialize_device(self.dev)["unconfirmed"], self.dev.unconfirmed)


class NewAndStoredDevicesTests(unittest.TestCase):
    def test_nothing_is_confirmed_before_the_first_status(self):
        self.assertEqual(RL_Device(addr=NODE_1, dev_type=4, name="n").unconfirmed, ALL)


class AfterAStartOfTheHostTests(radio_tests.HostWithRadio):
    def test_the_last_values_unconfirmed(self):
        """Every effect was shown as Solid (0) after a start."""
        stored = {}
        self.host._host_api.db.option = lambda key, default=None: stored.get(key, default)
        self.host._host_api.db.option_set = stored.__setitem__
        dev = self.known(NODE_1, 1)
        dev.update_from_status(5, 0, 9, 90, 7400, -40, 9)
        dev.colour_sent(7, effectId=5)
        self.host.save_to_db({})
        self.host.load_from_db()
        loaded = self.host.getDeviceFromAddress(NODE_1)
        self.assertIsNot(loaded, dev)
        self.assertEqual((loaded.effectId, loaded.brightness, loaded.unconfirmed), (9, 90, ALL))


if __name__ == "__main__":
    unittest.main()
