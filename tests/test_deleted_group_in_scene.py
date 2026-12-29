"""A scene step whose group was deleted sends nothing.

The number 0 that takes the group's place is also a target the operator can
choose ("Unconfigured"), so the step says whether it is one or the other.
"""

from __future__ import annotations

import os
import tempfile
import types
import unittest
from unittest import mock

from racelink.domain.fade import scene_notes
from racelink.services.fade_service import FadeResult
from racelink.services.scene_network_scope import _network_ids_for_target
from racelink.services.scene_runner_service import SceneRunnerService
from racelink.services.scenes_service import SceneService

COLOUR = {"mode": 1, "brightness": 100}
KNOWN = [0, 1, 2, 3]


def _colour(*groups):
    return {"kind": "rl_effect", "target": {"kind": "groups", "value": list(groups)}, "params": dict(COLOUR)}


def _fade(kind, *groups):
    return {"kind": "fade", "target": {"kind": kind, "value": list(groups)},
            "params": {"level": 30, "duration_ms": 1000}}


def _offset(groups, *children, mode="linear"):
    offset = {"mode": "linear", "base_ms": 0, "step_ms": 100}
    if mode == "explicit":
        offset = {"mode": "explicit", "values": [{"id": g, "offset_ms": 10 * g} for g in groups]}
    return {"kind": "offset_group", "target": {"kind": "groups", "value": list(groups)},
            "offset": offset, "actions": list(children)}


class DeletedGroup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "scenes.json")
        self.scenes = SceneService(storage_path=self.path, known_group_ids_getter=lambda: KNOWN)
        self.sent = []

        def note(kind):
            def send(*, targetGroup=None, targetDevice=None, **_kw):
                self.sent.append((kind, targetGroup))
                return True
            return send

        self.fades = []
        fade_service = mock.Mock()
        fade_service.send_fade.side_effect = lambda **kw: (
            self.fades.append((kw["only"], list(kw["groups"]))) or FadeResult())
        devices = [types.SimpleNamespace(addr=f"{g}", groupId=g) for g in KNOWN]
        self.controller = types.SimpleNamespace(
            device_repository=types.SimpleNamespace(list=lambda: devices),
            getDeviceFromAddress=lambda _addr: None,
            fade_service=fade_service,
        )
        control = types.SimpleNamespace(send_control=note("colour"), send_offset=note("offset"))
        self.runner = SceneRunnerService(
            controller=self.controller, scenes_service=self.scenes, control_service=control,
            sync_service=mock.Mock(),
        )

    def scene(self, *actions, delete):
        """Store the scene, delete one group, read it again from the file."""
        self.key = self.scenes.create(label="s", actions=list(actions))["key"]
        self.scenes.remap_group_ids({delete: 0})
        self.scenes = SceneService(storage_path=self.path, known_group_ids_getter=lambda: KNOWN)
        self.runner.scenes_service = self.scenes
        return self.scenes.get(self.key)["actions"]

    def run_scene(self):
        result = self.runner.run(self.key)
        return [a.state for a in result.actions]

    def test_the_step_sends_nothing_and_the_scene_goes_on(self):
        self.scene(_colour(2), _colour(3), delete=2)
        self.assertEqual(self.run_scene(), ["degraded", "ok"])
        self.assertEqual(self.sent, [("colour", 3)])

    def test_unconfigured_stays_a_target(self):
        self.scene(_colour(0), delete=2)
        self.assertEqual(self.run_scene(), ["ok"])
        self.assertEqual(self.sent, [("colour", 0)])

    def test_unconfigured_chosen_next_to_the_deleted_group(self):
        self.scene(_colour(0, 2), delete=2)
        self.run_scene()
        self.assertEqual(self.sent, [("colour", 0)])

    def test_the_other_groups_of_the_step(self):
        self.scene(_colour(1, 2), delete=2)
        self.assertEqual(self.run_scene(), ["ok"])
        self.assertEqual(self.sent, [("colour", 1)])

    def test_the_note_survives_saving_the_scene_again(self):
        actions = self.scene(_colour(2), delete=2)
        self.scenes.update(self.key, actions=actions)
        self.assertEqual(self.run_scene(), ["degraded"])
        self.assertEqual(self.sent, [])

    def test_a_new_choice_ends_it(self):
        self.scene(_colour(2), delete=2)
        self.scenes.update(self.key, actions=[_colour(0)])
        self.assertEqual(self.run_scene(), ["ok"])
        self.assertEqual(self.sent, [("colour", 0)])

    def test_the_rest_does_not_become_everybody(self):
        """All groups that are left are not all nodes: some are in no group."""
        actions = self.scene(_colour(1, 2, 3), delete=2)
        self.scenes.update(self.key, actions=actions)
        self.assertEqual(self.scenes.get(self.key)["actions"][0]["target"]["kind"], "groups")

    def test_offset_block_of_the_deleted_group(self):
        """Its children would go to everybody if only the group were left out."""
        everyone = {"kind": "rl_effect", "target": {"kind": "broadcast"}, "params": dict(COLOUR)}
        for mode in ("linear", "explicit"):
            with self.subTest(mode=mode):
                self.sent.clear()
                self.scene(_offset([2], everyone, mode=mode), delete=2)
                self.assertEqual(self.run_scene(), ["degraded"])
                self.assertEqual(self.sent, [])

    def test_offset_block_with_one_deleted_group(self):
        self.scene(_offset([1, 2], _colour(1), _colour(2)), delete=2)
        self.assertEqual(self.run_scene(), ["degraded"])
        self.assertIn(("colour", 1), self.sent)
        self.assertNotIn(("colour", 0), self.sent)
        self.assertNotIn(("offset", 255), self.sent)

    def test_offset_block_whose_children_have_no_receiver(self):
        self.scene(_offset([1, 2], _colour(2)), delete=2)
        self.assertEqual(self.run_scene(), ["degraded"])
        self.assertEqual(self.sent, [])

    def test_fades(self):
        self.scene(_fade("groups", 2), _fade("groups", 1, 2), _fade("except", 2), _fade("except", 1, 2), delete=2)
        self.assertEqual(self.run_scene(), ["degraded", "ok", "ok", "ok"])
        self.assertEqual(self.fades, [(True, [1]), (False, []), (False, [1])])

    def test_the_notes_of_the_editor_leave_it_out(self):
        actions = self.scene(_fade("groups", 1, 2), delete=2)
        notes = scene_notes(actions, group_names={0: "Unconfigured", 1: "Gate 1", 3: "Gate 3"}, step_ms=[0])
        self.assertEqual([n["text"].split(": ")[1].split(".")[0] for n in notes], ["Gate 1"])

    def test_no_network_is_named_for_it(self):
        target = self.scene(_colour(2), delete=2)[0]["target"]
        with mock.patch("racelink.services.scene_network_scope._network_id_from_group", return_value="net") as asked:
            self.assertEqual(list(_network_ids_for_target(self.controller, target)), [])
        asked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
