"""A scene when the network of a step has no gateway.

The step reaches nobody, and says so. The other steps are for other networks
and still make sense, so the scene goes on.
"""

from __future__ import annotations

import types
import unittest

from racelink.integrations.standalone._sim import RF_CONFIG_CHICANE
from racelink.services.scene_runner_service import SceneRunnerService
from racelink.services.sync_service import SyncService

from .test_group_message_routing import BUSY, COLOUR, Gateway, TwoNetworks
from .test_group_restore import GW_A, GW_B, NODE_3

NOT_IN_B = "not sent in network B (no gateway connected)"


def colour(kind, value=None):
    target = {"kind": kind} if value is None else {"kind": kind, "value": value}
    return {"kind": "rl_effect", "target": target, "params": dict(COLOUR), "flags_override": {}}


class SceneTests(TwoNetworks):
    def run_scene(self, *actions, **scene):
        runner = SceneRunnerService(
            controller=self.host, scenes_service=None, control_service=self.host.control_service,
            sync_service=SyncService(self.host, self.host.gateway_service), sleep=lambda _s: None)
        return runner.run("k", scene={"key": "k", "actions": list(actions), **scene})

    def states(self, result):
        return [(a.state, a.error) for a in result.actions]

    def fade(self, *groups):
        return {"kind": "fade", "target": {"kind": "groups", "value": list(groups)}, "level": 30, "duration_ms": 100}

    def test_one_gateway_of_another_network(self):
        """It was sent there before: the wrong network, and shown as sent."""
        self.start(self.a)
        shown = self.dev_b.effectId
        result = self.run_scene(colour("groups", [2]), colour("device", self.dev_b.addr), colour("groups", [1]))
        self.assertEqual(self.states(result), [("degraded", NOT_IN_B), ("degraded", NOT_IN_B), ("ok", None)])
        self.assertEqual((self.a.sent, self.dev_b.effectId), ([("control", 1)], shown))
        self.assertFalse(result.ok)

    def test_two_gateways_but_none_for_this_network(self):
        other = self.replace_b_by_another_network()
        result = self.run_scene(colour("groups", [2]), colour("groups", [1]))
        self.assertEqual(self.states(result), [("degraded", NOT_IN_B), ("ok", None)])
        self.assertEqual((self.a.sent, other.sent), ([("control", 1)], []))

    def test_a_step_for_all_names_the_network_it_missed(self):
        self.start(self.a)
        result = self.run_scene(colour("broadcast"), {"kind": "sync"}, colour("groups", [1]))
        self.assertEqual(self.states(result), [("degraded", NOT_IN_B)] * 2 + [("ok", None)])
        self.assertEqual([what for what, _group in self.a.sent], ["control", "sync", "control"])

    def test_a_network_without_devices_is_not_missed(self):
        self.host.device_repository.replace_all([self.dev_a])
        self.start(self.a)
        self.assertEqual(self.states(self.run_scene(colour("broadcast"))), [("ok", None)])

    def test_a_fade(self):
        self.a.send_fade = lambda **_fields: self.a._out("fade")
        self.start(self.a)
        result = self.run_scene(self.fade(2), self.fade(1))
        self.assertEqual([a.state for a in result.actions], ["degraded", "ok"])
        self.assertIn("network B (no gateway connected)", result.actions[0].error)

    def test_a_start_block(self):
        self.dev_b.dev_type, self.dev_b.caps = 50, 50
        self.dev_b.specials = {}
        self.start(self.a)
        step = {"kind": "startblock", "target": {"kind": "groups", "value": [2]}, "params": {}}
        result = self.run_scene(step, colour("groups", [1]))
        self.assertEqual(self.states(result), [("degraded", NOT_IN_B), ("ok", None)])
        self.assertEqual(self.a.sent, [("control", 1)])

    def test_a_container(self):
        self.start(self.a)
        container = {
            "kind": "offset_group", "target": {"kind": "groups", "value": [1, 2]},
            "offset": {"mode": "linear", "base_ms": 0, "step_ms": 100},
            "actions": [colour("groups", [1]), colour("groups", [2])],
        }
        result = self.run_scene(container, colour("groups", [1]))
        self.assertEqual(self.states(result), [("degraded", NOT_IN_B), ("ok", None)])
        children = result.actions[0].detail["children"]
        self.assertEqual([(c["ok"], c.get("degraded"), c.get("error")) for c in children],
                         [(True, None, None), (False, True, NOT_IN_B)])

    def test_a_gateway_that_cannot_send_still_stops_the_scene(self):
        self.start(self.a)
        for step in (colour("groups", [1]), colour("broadcast")):
            with self.subTest(step["target"]["kind"]):
                self.a.outcomes = [BUSY] * 10
                result = self.run_scene(step, colour("groups", [1]))
                self.assertEqual([a.state for a in result.actions], ["error", "skipped"])

    def test_no_gateway_at_all_still_stops_the_scene(self):
        self.start()
        for step in (colour("groups", [2]), self.fade(2)):
            with self.subTest(step["kind"]):
                result = self.run_scene(step, colour("groups", [1]))
                self.assertEqual([a.state for a in result.actions], ["error", "skipped"])

    def test_a_gateway_that_was_just_swapped_in(self):
        """It belongs to no network yet, and may be the right one."""
        new = Gateway("AA11BB22CC09", {}, RF_CONFIG_CHICANE)
        new.send_fade = lambda **_fields: new._out("fade")
        self.start(new)
        new.sent.clear()
        self.assertIsNone(new.network_id)
        result = self.run_scene(colour("groups", [2]), colour("device", self.dev_b.addr), self.fade(2))
        self.assertEqual(self.states(result), [("ok", None)] * 3)
        self.assertEqual([what for what, _group in new.sent][:2], ["control", "control"])


class DirectTests(TwoNetworks):
    """The same outside of scenes, with one gateway of another network."""

    def test_nothing_goes_out_on_the_wrong_network(self):
        self.start(self.a)
        control, stream = self.host.control_service, self.host.gateway_service.send_stream
        for name, send in (
            ("group", lambda: control.send_control(targetGroup=2, params=COLOUR)),
            ("device", lambda: control.send_control(targetDevice=self.dev_b, params=COLOUR)),
            ("preset", lambda: control.send_wled_preset(targetGroup=2, params={"presetId": 4, "brightness": 90})),
            ("offset", lambda: control.send_offset(targetGroup=2, mode="none")),
            ("stream to a group", lambda: stream(b"\x01", groupId=2).get("acked")),
            ("stream to a device", lambda: stream(b"\x01", device=self.dev_b).get("acked")),
        ):
            with self.subTest(name), self.assertLogs("racelink", "WARNING") as log:
                self.assertFalse(send())
                self.assertIn("'B'", "".join(log.output))
        self.assertEqual(self.a.sent, [])

    def test_devices_without_a_group(self):
        """Group 0 is in every network: shown only where it was sent."""
        self.dev_a.groupId = self.dev_b.groupId = 0
        self.a.nodes = {}
        self.start(self.a)
        self.assertTrue(self.host.control_service.send_control(targetGroup=0, params=COLOUR))
        self.assertEqual((self.dev_a.effectId, self.dev_b.effectId), (3, 0))
        self.dev_a.groupId = 1
        self.a.sent.clear()
        self.assertFalse(self.host.control_service.send_control(targetGroup=0, params=COLOUR))
        self.assertEqual(self.a.sent, [])

    def test_a_device_without_a_network(self):
        dev = self.known(NODE_3, 5, net=None)
        self.start(self.a)
        self.assertTrue(self.host.control_service.send_control(targetDevice=dev, params=COLOUR))


if __name__ == "__main__":
    unittest.main()
