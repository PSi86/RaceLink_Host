"""The scene step "Global Fade": storing, planning, running."""

from __future__ import annotations

import json
import os
import tempfile
import types
import unittest

from racelink.domain.flags import build_flags_byte
from racelink.services.control_service import ControlService
from racelink.services.dimming_watch import DimmingWatch
from racelink.services.dispatch_planner import plan_action_dispatch
from racelink.services.fade_service import FadeResult
from racelink.services.scene_cost_estimator import estimate_action
from racelink.services.scene_network_scope import scene_network_ids
from racelink.services.scene_runner_service import SceneRunnerService
from racelink.services.scenes_service import SceneService
from racelink.domain.network_boundary import validate_scene_scope_consistency


def _fade(kind="broadcast", *groups, level=30, duration_ms=2000):
    return {"kind": "fade", "target": {"kind": kind, **({"value": list(groups)} if groups else {})},
            "params": {"level": level, "duration_ms": duration_ms}}


class _WithStore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "rl_scenes.json")
        self.scenes = SceneService(storage_path=self.path)

    def _stored(self, *actions):
        key = self.scenes.create(label="s", actions=list(actions))["key"]
        return SceneService(storage_path=self.path).get(key)["actions"]


class StoreTests(_WithStore):
    def test_round_trip(self):
        steps = [_fade(), _fade("groups", 3, 1), _fade("except", 2, level=0, duration_ms=0)]
        stored = self._stored(*steps)
        self.assertEqual(stored[0], _fade())
        self.assertEqual(stored[1]["target"], {"kind": "groups", "value": [1, 3]})
        self.assertEqual(stored[2], _fade("except", 2, level=0, duration_ms=0))

    def test_settings_that_make_no_sense_are_refused(self):
        bad = {
            "only, without a group": {"target": {"kind": "groups", "value": []}},
            "except, without a group": {"target": {"kind": "except"}},
            "single device": {"target": {"kind": "device", "value": "AABBCCDDEEFF"}},
            "no target": {"target": None},
            "level above 100 %": {"params": {"level": 101, "duration_ms": 0}},
            "negative level": {"params": {"level": -1, "duration_ms": 0}},
            "no level": {"params": {"duration_ms": 0}},
            "longer than a minute": {"params": {"level": 0, "duration_ms": 60001}},
            "no params": {"params": None},
            "flags": {"flags_override": {"arm_on_sync": True}},
        }
        for name, change in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.scenes.create(label="x", actions=[{**_fade(), **change}])

    def test_except_is_for_fades_only(self):
        with self.assertRaises(ValueError):
            self.scenes.create(label="x", actions=[
                {"kind": "rl_preset", "target": {"kind": "except", "value": [1]}, "params": {"presetId": 1}}])

    def test_no_fade_inside_an_offset_group(self):
        with self.assertRaises(ValueError):
            self.scenes.create(label="x", actions=[{
                "kind": "offset_group", "target": {"kind": "broadcast"}, "offset": {"mode": "none"},
                "actions": [_fade()]}])

    def test_groups_follow_when_one_is_deleted_or_moved(self):
        self._stored(_fade("except", 2, 5), _fade("groups", 5))
        self.scenes.remap_group_ids({2: 0, 5: 4})
        self.assertEqual([a["target"]["value"] for a in self.scenes.get("s")["actions"]], [[0, 4], [4]])
        self.scenes.remap_group_ids({4: 7})
        self.assertEqual([a["target"]["value"] for a in self.scenes.get("s")["actions"]], [[0, 7], [7]])

    def test_a_copy_does_not_share_its_groups(self):
        self._stored(_fade("except", 2))
        self.scenes.get("s")["actions"][0]["target"]["value"].append(9)
        self.assertEqual(self.scenes.duplicate("s")["actions"], [_fade("except", 2)])

    def test_keep_dimming_is_on_or_absent(self):
        def step(**flags):
            return {"kind": "rl_preset", "target": {"kind": "broadcast"},
                    "params": {"presetId": 1}, "flags_override": flags}
        stored = self._stored(step(keep_dimming=True), step(keep_dimming=False), step(arm_on_sync=False))
        self.assertEqual([a["flags_override"] for a in stored],
                         [{"keep_dimming": True}, {}, {"arm_on_sync": False}])


class CopyBeforeFirstFadeTests(_WithStore):
    def _copy(self):
        path = self.scenes.copy_without_fades_path
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return [s["key"] for s in json.load(fh)["scenes"]]

    def test_copy_has_everything_from_before(self):
        self.scenes.create(label="old", actions=[{"kind": "sync"}])
        self.assertIsNone(self._copy())
        self.scenes.create(label="new", actions=[_fade()])
        self.assertEqual(self._copy(), ["old"])
        self.scenes.create(label="later", actions=[_fade()])
        self.assertEqual(self._copy(), ["old"])

    def test_copy_is_renewed_when_fades_come_back(self):
        self.scenes.create(label="old", actions=[{"kind": "sync"}])
        self.scenes.create(label="new", actions=[_fade()])
        self.scenes.delete("new")
        self.scenes.create(label="more", actions=[])
        self.scenes.update("old", actions=[_fade()])
        self.assertEqual(self._copy(), ["old", "more"])

    def test_first_scene_ever(self):
        self.scenes.create(label="new", actions=[_fade()])
        self.assertIsNone(self._copy())


class PlanTests(unittest.TestCase):
    def test_estimate_counts_what_goes_on_the_air(self):
        for step, known, packets in (
            (_fade(), [1, 2], 3), (_fade("groups", *range(1, 21)), [], 6), (_fade("except", 1), [1, 2], 3)):
            plan = plan_action_dispatch(step, known_group_ids=known)
            cost = estimate_action(step, known_group_ids=known)
            self.assertEqual((plan.packet_count, cost.packets), (packets, packets))
            self.assertGreater(cost.wall_clock_ms, 0)

    def test_keep_dimming_reaches_the_message(self):
        step = {"kind": "rl_effect", "target": {"kind": "groups", "value": [1]},
                "params": {"mode": 0, "brightness": 9}, "flags_override": {"keep_dimming": True}}
        op, = plan_action_dispatch(step, known_group_ids=[1]).ops
        sent = []
        transport = types.SimpleNamespace(
            send_control=lambda **kw: sent.append(kw["flags"]), send_preset=lambda **kw: sent.append(kw["flags"]))
        controller = types.SimpleNamespace(
            transport=transport, transports=[transport], transport_for_group=lambda _g: transport,
            transport_for_device=lambda _mac: None,
            group_repository=types.SimpleNamespace(list=lambda: []),
            device_repository=types.SimpleNamespace(list=lambda: [device]))
        controller.dimming_watch = DimmingWatch(controller, None)
        device = types.SimpleNamespace(addr="AABBCCDDEEFF", groupId=1, flags=0, brightness=0,
                                       effectId=0, presetId=0, dimmed=True, network_id=None)
        service = ControlService(controller, None)
        service.send_control(**op.payload)
        service.send_wled_preset(targetGroup=1, params={"presetId": 1, "keep_dimming": True})
        self.assertEqual([f & 0x40 for f in sent], [0x40, 0x40])
        # The bit belongs to the message: neither shown nor sent again later.
        self.assertTrue(device.dimmed)
        self.assertEqual(device.flags & 0xC0, 0)
        service.send_control(targetGroup=1, params={"mode": 0, "brightness": 9})
        self.assertEqual(sent[-1] & 0x40, 0)
        self.assertIsNone(device.dimmed)

    def test_flag_bit(self):
        self.assertEqual(build_flags_byte(keep_dimming=True), 0x40)


class _Fades:
    def __init__(self, result=None):
        self.result = result or FadeResult()
        self.calls = []

    def send_fade(self, **kw):
        self.calls.append(kw)
        return self.result


class RunTests(unittest.TestCase):
    def _run(self, *actions, result=None, scope=None, networks=("a", "b")):
        self.fades = _Fades(result)
        controller = types.SimpleNamespace(
            fade_service=self.fades,
            network_repository=types.SimpleNamespace(
                list=lambda: [types.SimpleNamespace(id=n) for n in networks]),
            group_repository=types.SimpleNamespace(
                list=lambda: [types.SimpleNamespace(network_id=n) for n in (None, "a", "b")]),
            device_repository=types.SimpleNamespace(list=lambda: []))
        runner = SceneRunnerService(controller=controller, scenes_service=None, control_service=None,
                                    sync_service=None, sleep=lambda _s: None)
        return runner.run("k", scene={"key": "k", "actions": list(actions),
                                      "network_scope": scope or {"mode": "auto"}})

    def test_only_these_groups(self):
        result = self._run(_fade("groups", 1))
        self.assertTrue(result.ok)
        call, = self.fades.calls
        call.pop("target")  # a named group goes to the network it is in
        self.assertEqual(call, {"only": True, "groups": [1], "level": 76, "duration_ms": 2000})

    def test_scene_with_nothing_but_a_fade_reaches_all_networks(self):
        for step in (_fade(), _fade("except", 1)):
            self._run(step)
            self.assertEqual(self.fades.calls[0]["target"].network_ids, ("a", "b"))
            self.assertFalse(self.fades.calls[0]["only"])

    def test_pinned_networks(self):
        self._run(_fade(), scope={"mode": "explicit", "network_ids": ["b"]})
        self.assertEqual(self.fades.calls[0]["target"].network_ids, ("b",))

    def test_pinned_networks_that_are_gone_reach_nobody(self):
        result = self._run(_fade(), scope={"mode": "explicit", "network_ids": ["gone"]})
        self.assertEqual(self.fades.calls, [])
        self.assertFalse(result.ok)

    def test_failed_network_is_named_and_stops_the_scene(self):
        result = self._run(_fade(), _fade(), result=FadeResult(failed=(("network Start", "no gateway connected"),)))
        self.assertEqual([a.state for a in result.actions], ["error", "skipped"])
        self.assertIn("network Start", result.actions[0].error)

    def test_nobody_there_does_not_stop_the_scene(self):
        result = self._run(_fade("groups", 1), _fade(), result=FadeResult(nobody=True))
        self.assertEqual([a.state for a in result.actions], ["degraded", "degraded"])

    def test_exceptions_outside_the_pinned_networks_are_no_conflict(self):
        self._run()
        controller = types.SimpleNamespace(
            network_repository=types.SimpleNamespace(list=lambda: [types.SimpleNamespace(id="a")]),
            group_repository=types.SimpleNamespace(
                list=lambda: [types.SimpleNamespace(network_id=n) for n in (None, "a", "b")]))
        scene = {"actions": [_fade("except", 2)], "network_scope": {"mode": "explicit", "network_ids": ["a"]}}
        validate_scene_scope_consistency(scene, controller=controller)
        self.assertEqual(scene_network_ids({"actions": scene["actions"]}, controller=controller), ("a",))


if __name__ == "__main__":
    unittest.main()
