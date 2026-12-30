"""Pilots for all start blocks, and for two of them that show the same slot."""

from __future__ import annotations

import unittest

from racelink.services.scene_runner_service import SceneRunnerService
from racelink.services.sync_service import SyncService

from .test_group_message_routing import TwoNetworks
from .test_group_restore import NODE_1, NODE_3

STREAM = ("stream", None)
NOT_IN_B = "not sent in network B (no gateway connected)"


class StartBlockSteps(TwoNetworks):
    def setUp(self):
        super().setUp()
        self.start_block(self.dev_a, slot=1)

    def start_block(self, dev, *, slot):
        dev.dev_type = dev.caps = 50
        dev.specials = {"startblock_slots": 1, "startblock_first_slot": slot}
        return dev

    def step(self, target, **scene):
        """State and error of one start block step."""
        runner = SceneRunnerService(
            controller=self.host, scenes_service=None, control_service=self.host.control_service,
            sync_service=SyncService(self.host, self.host.gateway_service), sleep=lambda _s: None)
        action = {"kind": "startblock", "target": target, "params": {"fn_key": "startblock_control"}}
        result = runner.run("k", scene={"key": "k", "actions": [action], **scene}).actions[0]
        return result.state, result.error


class AllStartBlocksTests(StartBlockSteps):
    """The editor offers "Broadcast" for this step. The host looked for start blocks in a group 255."""

    ALL = {"kind": "broadcast"}

    def test_in_every_network(self):
        self.start_block(self.dev_b, slot=1)
        self.start(self.a, self.b)
        self.assertEqual(self.step(self.ALL), ("ok", None))
        self.assertEqual((self.a.sent, self.b.sent), ([STREAM], [STREAM]))

    def test_a_slot_goes_only_where_it_is_shown(self):
        self.start_block(self.dev_b, slot=2)
        self.start(self.a, self.b)
        self.assertEqual(self.step(self.ALL), ("ok", None))
        self.assertEqual((self.a.sent, self.b.sent), ([STREAM], [STREAM]))

    def test_only_in_the_networks_of_the_scene(self):
        self.start_block(self.dev_b, slot=1)
        self.start(self.a, self.b)
        scope = {"mode": "explicit", "network_ids": ["net-a"]}
        self.assertEqual(self.step(self.ALL, network_scope=scope), ("ok", None))
        self.assertEqual((self.a.sent, self.b.sent), ([STREAM], []))

    def test_a_network_without_a_gateway_is_named(self):
        self.start_block(self.dev_b, slot=1)
        self.start(self.a)
        self.assertEqual(self.step(self.ALL), ("degraded", NOT_IN_B))
        self.assertIn(STREAM, self.a.sent)

    def test_a_network_without_a_start_block_is_not_missed(self):
        self.start(self.a)
        self.assertEqual(self.step(self.ALL), ("ok", None))

    def test_there_is_none(self):
        self.dev_a.dev_type = self.dev_a.caps = 10
        self.start(self.a, self.b)
        self.assertEqual(self.step(self.ALL), ("degraded", "there is no start block"))
        self.assertEqual((self.a.sent, self.b.sent), ([], []))

    def test_the_start_block_that_is_off_is_named(self):
        """Its slot is also shown by one that has answered."""
        self.start_block(self.dev_b, slot=1).name = "Start 2"
        self.b.nodes = {}
        self.start(self.a, self.b)
        self.assertEqual(self.step(self.ALL), ("degraded", "no confirmation from Start 2 for slot 1"))

    def test_a_device_nobody_can_reach_is_not_confirmed(self):
        third = self.known(NODE_3, 3, net="net-c")
        self.start(self.a, self.b)
        result = self.host.gateway_service.send_stream(
            b"\x01", groupId=255, expected_devices=[self.dev_a, self.dev_b, third])
        self.assertEqual(result, {"expected": 3, "acked": 2, "silent": [NODE_3]})


class SameSlotTests(StartBlockSteps):
    GROUP = {"kind": "groups", "value": [1]}

    def setUp(self):
        super().setUp()
        self.second = self.start_block(self.known(NODE_3, 1), slot=1)
        self.second.name = "Second"

    def test_the_one_that_is_offline_is_named(self):
        """The host waited for the other one only, and showed the step as done."""
        self.start(self.a)
        self.dev_a.link_online, self.second.link_online = True, False
        self.assertEqual(self.step(self.GROUP), ("degraded", "no confirmation from Second for slot 1"))
        self.assertEqual(self.a.sent, [STREAM])

    def test_one_that_is_back_and_answers(self):
        self.a.nodes = {NODE_1: 1, NODE_3: 1}
        self.start(self.a)
        self.dev_a.link_online, self.second.link_online = True, False
        self.assertEqual(self.step(self.GROUP), ("ok", None))
        self.assertTrue(self.second.link_online)


class OrderTests(StartBlockSteps):
    """The host waits for the answer of one that is off. The others must not wait with it."""

    def slots_sent(self, target):
        """``(gateway, slot)`` in the order in which they went out."""
        order = []
        for name, radio in (("a", self.a), ("b", self.b)):
            send = radio.send_stream
            radio.send_stream = lambda *, recv3, payload, name=name, send=send: (
                order.append((name, payload[1])), send(recv3=recv3, payload=payload))[1]
        self.step(target)
        return order

    def test_the_network_with_a_start_block_that_is_on_comes_first(self):
        self.start_block(self.dev_b, slot=1)
        self.a.nodes = {}
        self.start(self.a, self.b)
        self.dev_a.link_online, self.dev_b.link_online = False, True
        self.assertEqual(self.slots_sent({"kind": "broadcast"}), [("b", 1), ("a", 1)])

    def test_the_slots_of_a_start_block_that_is_on_come_first(self):
        second = self.start_block(self.known(NODE_3, 1), slot=3)
        self.a.nodes = {NODE_3: 1}
        self.start(self.a)
        self.dev_a.link_online, second.link_online = False, True
        self.assertEqual(self.slots_sent({"kind": "groups", "value": [1]}), [("a", 3), ("a", 1)])

    def test_the_slots_keep_their_order_otherwise(self):
        self.dev_a.specials["startblock_slots"] = 3
        self.start(self.a)
        self.dev_a.link_online = True
        self.assertEqual(self.slots_sent({"kind": "groups", "value": [1]}), [("a", 1), ("a", 2), ("a", 3)])


if __name__ == "__main__":
    unittest.main()
